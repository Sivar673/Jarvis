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
        self._stream = self._socket.makefile("rwb")
        self._lock = threading.Lock()
        self.session_id = self._call("hello", {})["session"]

    # -- transport -------------------------------------------------------

    def _call(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self._stream.write(encode({"method": method, "params": params}))
            self._stream.flush()
            line = self._stream.readline()
        if not line:
            raise ConnectionError("broker service closed the connection")
        reply = decode(line)
        if "error" in reply:
            raise ProtocolError(reply["error"])
        return reply

    def close(self) -> None:
        with self._lock:
            self._stream.close()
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

    def add_standing_grant(self, tool: str, *, reason: str,
                           path_prefix: str | None = None,
                           authority: str = "manual") -> str:
        return self._call("add_standing_grant", {
            "tool": tool, "reason": reason, "path_prefix": path_prefix,
            "authority": authority,
        })["describe"]

    def status(self) -> dict[str, Any]:
        return self._call("status", {})
