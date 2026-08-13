"""Client for the broker service. Deliberately thin and deliberately dumb.

Every decision is the service's. This module opens a socket, serializes a
request, and returns what it is told. It holds no policy, no taint, no session
and no grant, and the shape of the API is the argument: **there is no method
here that lets a client assert anything about provenance.**

That absence is the fix for the Phase 2 taint defect. In-process, propagating
taint across a boundary was something a caller had to remember; the failure
mode was silence and it failed open. Here a client names a turn and the
service looks up what that turn has ingested. A client that wanted to claim
its turn was clean would have to add a protocol field, a server handler and a
code path to honour it — three visible changes rather than one forgotten line.

## Redemption returns a real `Grant`

`redeem()` constructs a local `Grant` from the service's answer, which means
this module is the second place in the codebase that can construct one. That
is worth being explicit about, because Phase 1 leaned on there being exactly
one.

It is safe, and the reason is not "we are careful here". A forged local
`Grant` would let a compromised client bypass *its own executor wrapper* — but
that process could do the syscall directly and skip the executor entirely, so
forging buys nothing it did not already have. The authorization that matters
happened on the other side of the socket and cannot be forged from here. The
local object is a carrier for an answer already given, not the answer.
"""

from __future__ import annotations

import contextlib
import queue
import socket
import threading
from pathlib import Path
from typing import Any

from jarvis.broker import _MINT, Grant
from jarvis.errors import ApprovalRequired, Denied, KillSwitchEngaged
from jarvis.paths import ResolvedPath
from jarvis.provenance import Channel
from jarvis.service.protocol import ProtocolError, Verdict, decode, encode
from jarvis.tiers import Origin, Tier

_CLOSED = object()
"""Sentinel the reader pushes so a waiting call fails fast rather
than sitting on its timeout after the socket dies."""


class BrokerClient:
    """One connection to the broker service.

    Handles are connection-bound, so a client that authorizes must be the one
    that redeems. Sharing a client across threads is fine — calls are
    serialized by a lock — but handing a handle to a *different* client is
    refused by the service.
    """

    def __init__(self, address: Path | str, *, timeout: float = 30.0):
        self.address = str(address)
        self._socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._socket.settimeout(timeout)
        self._socket.connect(self.address)
        self._socket.settimeout(None)   # the reader blocks; see _read_loop
        self._stream = self._socket.makefile("rwb")
        self._lock = threading.RLock()
        self._write_lock = threading.Lock()
        self._timeout = timeout
        self._replies: queue.Queue = queue.Queue()
        self.events: queue.Queue = queue.Queue()
        self._reader = threading.Thread(target=self._read_loop,
                                        name="broker-reader", daemon=True)
        self._reader.start()
        self.session_id = self._call("hello", {})["session"]

    # -- transport -------------------------------------------------------

    def _call(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        """Send a request and wait for its reply.

        Replies and events share one connection, so a dedicated reader thread
        owns the read side and sorts frames into two queues. The obvious
        alternative — read inline and divert anything event-shaped — does not
        work: it needs a socket timeout, and a timeout on a socket with a
        buffered `makefile` poisons the reader permanently
        ("cannot read from timed out object"). One blocking reader, no
        timeouts, no poisoning.
        """
        with self._lock:
            with self._write_lock:
                self._stream.write(encode({"method": method, "params": params}))
                self._stream.flush()
            try:
                frame = self._replies.get(timeout=self._timeout)
            except queue.Empty:
                raise ConnectionError(
                    f"broker did not answer {method!r} within {self._timeout}s"
                ) from None
        if frame is _CLOSED:
            raise ConnectionError("broker service closed the connection")
        if "error" in frame:
            raise ProtocolError(frame["error"])
        return frame

    def _read_loop(self) -> None:
        """Own the read side. Blocking, no timeouts, until the socket closes."""
        try:
            for line in self._stream:
                if not line.strip():
                    continue
                try:
                    frame = decode(line)
                except ProtocolError:
                    continue
                if "event" in frame:
                    self.events.put(frame)
                else:
                    self._replies.put(frame)
        except (OSError, ValueError):
            pass
        finally:
            self._replies.put(_CLOSED)

    def subscribe(self) -> None:
        """Receive events on this connection. Not authorization for anything.

        A subscriber sees what the assistant is doing; it cannot cause
        anything to happen except through the same `authorize`/`approve` calls
        every other client makes.
        """
        self._call("subscribe", {})

    def next_event(self, timeout: float = 1.0) -> dict[str, Any] | None:
        try:
            return self.events.get(timeout=timeout)
        except queue.Empty:
            return None

    def publish(self, turn_id: str, kind: str, **payload: Any) -> int:
        """Announce something the broker cannot observe. Display-only.

        Refused for `approval_pending`, `approval_resolved` and `halted`:
        those are broker-originated, and a client that could forge one could
        draw an approval dialog for an action nobody proposed.
        """
        return self._call("publish", {"turn_id": turn_id, "kind": kind,
                                      "payload": payload})["delivered"]

    def report_usage(self, turn_id: str, *, input_tokens: int = 0,
                     output_tokens: int = 0,
                     cached_input_tokens: int = 0) -> dict[str, Any]:
        return self._call("report_usage", {
            "turn_id": turn_id, "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cached_input_tokens": cached_input_tokens,
        })

    def close(self) -> None:
        with contextlib.suppress(OSError):
            self._socket.shutdown(socket.SHUT_RDWR)   # unblocks the reader
        self._reader.join(timeout=1.0)
        with contextlib.suppress(OSError, ValueError):
            self._stream.close()
        with contextlib.suppress(OSError):
            self._socket.close()

    def __enter__(self) -> "BrokerClient":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    # -- turns and provenance --------------------------------------------

    def begin_turn(self, *, user_present: bool = True) -> str:
        return self._call("begin_turn", {"user_present": user_present})["turn_id"]

    def end_turn(self, turn_id: str) -> None:
        self._call("end_turn", {"turn_id": turn_id})

    def ingest(self, turn_id: str, channel: Channel, locator: str,
               content: str | bytes) -> dict[str, Any]:
        """Record untrusted content against a turn.

        Note what this does *not* return: a token the caller then has to
        attach to later requests. Ingestion has no client-side consequence at
        all — the service remembers, and every subsequent authorization on
        that turn sees it whether this process makes it or another one does.
        """
        if isinstance(content, bytes):
            content = content.decode("utf-8", errors="replace")
        return self._call("ingest", {
            "turn_id": turn_id, "channel": channel.value,
            "locator": locator, "content": content,
        })

    # -- authorization ---------------------------------------------------

    def authorize(
        self,
        *,
        tool: str,
        args: dict[str, Any],
        turn_id: str,
        origin: Origin = Origin.INFERRED,
        path_args: tuple[str, ...] = (),
        writes: bool = False,
        tainted_args: frozenset[str] = frozenset(),
    ) -> Verdict:
        """Ask for authorization. Returns a verdict; never raises on refusal.

        Refusal is a value here rather than an exception because the overlay
        has to *render* refusals, and an exception type does not cross a
        socket. `authorize_or_raise` restores the in-process behaviour for
        callers that want it.
        """
        return Verdict.from_wire(self._call("authorize", {
            "tool": tool, "args": args, "turn_id": turn_id,
            "origin": origin.value, "path_args": list(path_args),
            "writes": writes, "tainted_args": sorted(tainted_args),
        }))

    def authorize_or_raise(self, **kwargs: Any) -> Grant:
        """In-process semantics: a Grant or an exception.

        Existing executors were written against this shape, so keeping it
        means the move to a service is not also a rewrite of every tool.
        """
        verdict = self.authorize(**kwargs)
        if verdict.halted:
            raise KillSwitchEngaged(verdict.denied_reason)
        if verdict.needs_approval:
            raise ApprovalRequired(verdict.prompt)
        if not verdict.granted:
            raise Denied(verdict.denied_reason, rule=verdict.denied_rule)
        return self.redeem(verdict.handle)

    def redeem(self, handle: str) -> Grant:
        """Exchange a handle for the authorization it names. Single-use."""
        reply = self._call("redeem", {"handle": handle})
        facts = {
            name: ResolvedPath(original=raw["original"],
                               resolved=Path(raw["resolved"]),
                               tail_exists=raw["tail_exists"])
            for name, raw in reply.get("path_facts", {}).items()
        }
        return Grant(
            grant_id=reply["grant_id"], tool=reply["tool"],
            resolved_args=reply["resolved_args"], tier=Tier(reply["tier"]),
            rule=reply["rule"], turn_id=reply["turn_id"],
            issued_at=0.0, expires_at=float("inf"),
            path_facts=facts, via=reply.get("via", ""), _mint=_MINT,
        )

    # -- approval and policy ---------------------------------------------

    def approve(self, turn_id: str, args_digest: str, *, channel: str) -> None:
        """Record consent for a prompt the *service* issued.

        Only a digest crosses the wire, never a prompt. The service looks up
        the prompt it produced and approves that one, so a client cannot
        approve an action it described to itself — see server._rpc_approve.
        """
        self._call("approve", {"turn_id": turn_id, "args_digest": args_digest,
                               "channel": channel})

    # -- memory ----------------------------------------------------------
    #
    # Note what these do not have: any way to write a record's provenance, or
    # to ask for content without a turn to readmit it into. Both absences are
    # the same absence as `ingest` having no return value the caller must
    # carry — the service remembers, the client names.

    def memory_write(self, turn_id: str, key: str, content: str, *,
                     tier: str = "working",
                     origin: Origin = Origin.INFERRED) -> dict[str, Any]:
        return self._call("memory_write", {
            "turn_id": turn_id, "key": key, "content": content,
            "tier": tier, "origin": origin.value,
        })

    def memory_recall(self, turn_id: str, *, key: str | None = None,
                      contains: str | None = None, tier: str | None = None,
                      limit: int = 10,
                      origin: Origin = Origin.INFERRED) -> dict[str, Any]:
        """Recall against a turn. The turn is not optional and cannot be.

        By the time this returns, any tainted record's provenance has already
        been readmitted into `turn_id` on the service side. A client cannot
        receive memory content without the turn it belongs to learning where
        that content came from.
        """
        return self._call("memory_recall", {
            "turn_id": turn_id, "key": key, "contains": contains,
            "tier": tier, "limit": limit, "origin": origin.value,
        })

    def memory_forget(self, turn_id: str, key: str, *,
                      origin: Origin = Origin.USER_DIRECTED) -> dict[str, Any]:
        return self._call("memory_forget", {"turn_id": turn_id, "key": key,
                                            "origin": origin.value})

    def memory_status(self) -> dict[str, Any]:
        return self._call("memory_status", {})

    def add_standing_grant(self, tool: str, *, reason: str,
                           path_prefix: str | None = None,
                           authority: str = "manual") -> str:
        return self._call("add_standing_grant", {
            "tool": tool, "reason": reason, "path_prefix": path_prefix,
            "authority": authority,
        })["describe"]

    def status(self) -> dict[str, Any]:
        return self._call("status", {})
