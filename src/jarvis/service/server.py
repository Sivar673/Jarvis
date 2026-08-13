"""The broker as a service. One writer, one session, one place taint lives.

Phase 2 shipped three defects that only fire once a second process exists, and
they are not three problems. They are one problem — *state that has to be
shared was living in whichever process happened to touch it first* — wearing
three costumes:

    taint       lived in a `TurnContext` in one process's memory, so the
                other process's turn looked clean. Failed **open**.
    audit       two `AuditLog` writers raced between reading the previous
                hash and appending. Reproduced: chain broke at line 4 of 80.
    session     `StandingGrants` is deliberately in-memory, so two processes
                were necessarily two sessions.

Moving the broker behind a socket fixes all three by construction rather than
by discipline, because there is exactly one of each thing again:

    one `TurnRegistry`  taint is looked up by turn_id, not sent. A client
                        cannot understate it because it never holds it.
    one `AuditLog`      every decision is serialized through one lock in one
                        process, so the read-then-append race cannot occur.
    one `StandingGrants` two clients are one session, and it is still in
                        memory — the no-file property survives the move.

## What this costs, stated rather than buried

The type system was the enforcement. Holding a `Grant` proved authorization
because there was one constructor. That is gone over a wire and handles
replace it — see handles.py.

The socket is new attack surface. It is `0600` and the peer uid is checked,
which is the honest limit: **everything here runs as one uid, so the broker
cannot distinguish the overlay from any other program the user runs**,
including anything `shell.run` starts. That is not a regression — `shell.run`
could already touch the filesystem directly, and asking the broker for a grant
gets it nothing it did not have — but it means peer-uid is authentication of
the *user*, not of the *program*. Code-signature checks on the peer pid would
fix it and are not implemented.

## Threading

One thread per connection, one lock around every broker call. The lock is not
an optimisation detail; it *is* the single-writer guarantee. Serializing every
authorization through it is what makes the audit chain sound, and the measured
cost of the whole round trip is 26µs against a 560ms speech-to-text stage.
"""

from __future__ import annotations

import contextlib
import os
import socket
import struct
import threading
import time
from pathlib import Path
from typing import Any, Iterator

from jarvis.approval import mint
from jarvis.audit import AuditLog
from jarvis.broker import GRANT_TTL_SECONDS, Broker, ToolRequest
from jarvis.config import PolicyConfig
from jarvis.device import UNKNOWN, Device, DeviceResolver
from jarvis.errors import ApprovalRequired, Denied, KillSwitchEngaged
from jarvis.killswitch import KillSwitch
from jarvis.memory import WORKING, MemoryStore, content_digest as mem_digest
from jarvis.provenance import Channel, IngestRecorder, TurnContext
from jarvis.service import events as ev
from jarvis.service.events import CostTracker, EventBus, Pricing, Usage
from jarvis.service.handles import HandleTable, RedemptionError
from jarvis.service.protocol import (
    PROTOCOL_VERSION,
    PromptWire,
    ProtocolError,
    Verdict,
    decode,
    encode,
    redact,
)
from jarvis.standing import Authority, StandingGrants
from jarvis.tiers import Origin

MAX_SOCKET_PATH = 100
"""AF_UNIX paths are bounded by `sun_path`, ~104 bytes on macOS and 108 on
Linux. Exceeding it gives a bare `OSError: AF_UNIX path too long` from bind,
which is a genuinely confusing thing to hit from a config change, so the
length is checked here with a message that names the fix."""

TURN_IDLE_SECONDS = 1800.0
"""How long a turn's taint is retained after its last use.

Taint has to outlive the call that recorded it — the whole point is that a
later action in the same turn inherits it — but it must not accumulate for the
life of the service. This is a memory bound, not a security parameter: a
swept turn returns to looking clean, so the sweep is deliberately long
relative to any real turn."""


class TurnRegistry:
    """Every live turn's provenance, keyed by id. The service's memory.

    This is the object that fixes the taint defect. Clients name a turn; they
    do not carry it. There is no protocol field through which a client could
    claim a turn is clean, so "forgot to propagate taint" stops being possible
    rather than becoming a code-review item.
    """

    def __init__(self, recorder: IngestRecorder | None = None) -> None:
        self._turns: dict[str, TurnContext] = {}
        self._touched: dict[str, float] = {}
        self._lock = threading.Lock()
        self._recorder = recorder
        """Anchors each ingestion in the audit log — see chain.py.

        Without it a turn's taint is only ever *this object's* memory, and
        this object sweeps. That is the Phase 4 defect: sweeping a turn used
        to be free because nothing outlived it."""

    def begin(self, *, user_present: bool, device: Device = UNKNOWN) -> TurnContext:
        turn = TurnContext(user_present=user_present, recorder=self._recorder,
                           device=device)
        with self._lock:
            self._sweep_locked()
            self._turns[turn.turn_id] = turn
            self._touched[turn.turn_id] = time.time()
        return turn

    def get(self, turn_id: str) -> TurnContext:
        with self._lock:
            turn = self._turns.get(turn_id)
            if turn is None:
                raise ProtocolError(f"unknown turn {turn_id!r}; call begin_turn first")
            self._touched[turn_id] = time.time()
            return turn

    def end(self, turn_id: str) -> None:
        with self._lock:
            self._turns.pop(turn_id, None)
            self._touched.pop(turn_id, None)

    def _sweep_locked(self) -> None:
        cutoff = time.time() - TURN_IDLE_SECONDS
        for turn_id in [t for t, at in self._touched.items() if at < cutoff]:
            self._turns.pop(turn_id, None)
            self._touched.pop(turn_id, None)

    def __len__(self) -> int:
        with self._lock:
            return len(self._turns)


class BrokerService:
    """Serves `Broker` over a unix socket. Owns all shared state."""

    def __init__(
        self,
        config: PolicyConfig,
        *,
        socket_path: Path | None = None,
        standing: StandingGrants | None = None,
        pricing: Pricing | None = None,
        devices: DeviceResolver | None = None,
    ):
        self.config = config
        self.audit = AuditLog(config.audit_path)          # the only writer
        self.killswitch = KillSwitch(config.killswitch_path)
        self.standing = standing or StandingGrants()      # the only session
        self.broker = Broker(config, audit=self.audit,
                             killswitch=self.killswitch, standing=self.standing,
                             on_session_detached=self._session_detached)
        self.chain = self.broker.chain                     # the durable half
        self.turns = TurnRegistry(self.chain.recorder)     # the live half
        self.memory = MemoryStore(config.memory_path, config.memory,
                                  self.chain, self.audit)  # the only store
        self.handles = HandleTable(ttl=GRANT_TTL_SECONDS)
        self.bus = EventBus()
        self.cost = CostTracker(pricing)
        self.devices = devices or DeviceResolver()
        """Names the device behind each connection.

        A resolver rather than a protocol field, because a client that could
        say which device it is could say it was the laptop. See device.py."""

        self._device_by_connection: dict[int, Device] = {}
        self._pending: dict[tuple[str, str], Any] = {}
        """Prompts this service actually issued, keyed by (turn, digest).

        The approval channels render from these and only these. A client
        cannot approve a prompt the broker never produced, and cannot approve
        arguments other than the ones in it — see `_rpc_approve` and the
        overlay's renderer."""

        self.socket_path = socket_path or (config.audit_path.parent / "broker.sock")
        self._lock = threading.Lock()
        self._server: socket.socket | None = None
        self._threads: list[threading.Thread] = []
        self._stop = threading.Event()
        self._next_connection = 0
        self._connections: dict[int, socket.socket] = {}
        self._streams: dict[int, tuple[Any, threading.Lock]] = {}

    # -- lifecycle -------------------------------------------------------

    @contextlib.contextmanager
    def running(self) -> Iterator[Path]:
        address = self.start()
        try:
            yield address
        finally:
            self.stop()

    def start(self) -> Path:
        if len(str(self.socket_path)) > MAX_SOCKET_PATH:
            raise ValueError(
                f"socket path is {len(str(self.socket_path))} bytes, over the "
                f"{MAX_SOCKET_PATH}-byte AF_UNIX limit: {self.socket_path}. "
                f"Pass a shorter socket_path — the socket does not have to sit "
                f"next to the audit log."
            )
        if self.socket_path.exists():
            self.socket_path.unlink()
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)

        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(str(self.socket_path))
        # 0600 before listen: no window in which another uid could connect.
        os.chmod(self.socket_path, 0o600)
        server.listen(16)
        server.settimeout(0.1)
        self._server = server

        thread = threading.Thread(target=self._accept_loop, name="broker-accept",
                                  daemon=True)
        thread.start()
        self._threads.append(thread)
        self.audit.write("service_started", socket=str(self.socket_path),
                         protocol=PROTOCOL_VERSION)
        return self.socket_path

    def stop(self) -> None:
        """Shut the service down and revoke everything it was holding.

        Connections are shut down rather than waited on. A connection thread
        sits blocked in `readline` until its client sends something, so
        joining first meant waiting the full timeout for every client that had
        not politely disconnected — 25 seconds across one test file. Closing
        the read side unblocks them immediately.

        Live handles are dropped before anything else. A handle is an
        authorization; the service going away must revoke, not merely stop
        answering. Same reasoning as the kill switch clearing standing grants.
        """
        self._stop.set()
        self.handles.revoke_all()

        if self._server is not None:
            with contextlib.suppress(OSError):
                self._server.close()
            self._server = None

        for connection in list(self._connections.values()):
            with contextlib.suppress(OSError):
                connection.shutdown(socket.SHUT_RDWR)
            with contextlib.suppress(OSError):
                connection.close()
        self._connections.clear()

        for thread in self._threads:
            thread.join(timeout=2.0)
        self._threads.clear()
        with contextlib.suppress(FileNotFoundError):
            self.socket_path.unlink()

    def _accept_loop(self) -> None:
        """Accept forever. One bad connection must never kill the listener.

        The first version of this let an exception from the peer check escape,
        which killed the thread and turned the service into a black hole: it
        held the socket, accepted nothing, and said nothing. Clients hung until
        their own timeouts. A listener that dies silently is worse than one
        that refuses loudly, so everything per-connection is contained and
        audited here.
        """
        while not self._stop.is_set():
            server = self._server
            if server is None:
                return
            try:
                connection, _ = server.accept()
            except (socket.timeout, TimeoutError):
                continue
            except OSError:
                return

            try:
                permitted = self._peer_is_permitted(connection)
            except Exception as exc:  # noqa: BLE001 - see docstring
                self.audit.write("service_peer_check_failed",
                                 error=f"{type(exc).__name__}: {exc}")
                permitted = False
            if not permitted:
                with contextlib.suppress(OSError):
                    connection.close()
                continue

            self._next_connection += 1
            thread = threading.Thread(
                target=self._serve, args=(connection, self._next_connection),
                name=f"broker-conn-{self._next_connection}", daemon=True,
            )
            self._connections[self._next_connection] = connection
            thread.start()
            self._threads.append(thread)

    def _peer_is_permitted(self, connection: socket.socket) -> bool:
        """Reject any peer that is not this uid.

        The socket mode already enforces this. The check is here because modes
        can be changed after bind, and because a refusal deserves an audit line.

        Platform detail worth writing down, because both halves of it were
        wrong first time and one masked the other:

          Linux   SO_PEERCRED yields `struct ucred {pid, uid, gid}` — uid is
                  the *second* field.
          macOS   there is no `socket.SOL_LOCAL` constant in Python. The level
                  is 0 and LOCAL_PEERCRED is 1, and the payload is
                  `struct xucred {u_int cr_version; uid_t cr_uid; ...}` — so
                  uid is again the second field, not the first. Reading the
                  first gives `cr_version`, which is 0, which matches no real
                  uid and refuses every connection.

        What this authenticates is the *user*, never the program. See the
        module docstring.
        """
        try:
            if hasattr(socket, "SO_PEERCRED"):
                raw = connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED,
                                            struct.calcsize("3i"))
                _pid, uid, _gid = struct.unpack("3i", raw)
            else:
                _SOL_LOCAL, _LOCAL_PEERCRED = 0, 0x001
                raw = connection.getsockopt(_SOL_LOCAL, _LOCAL_PEERCRED,
                                            struct.calcsize("IIh"))
                _version, uid = struct.unpack("II", raw[:8])
        except OSError:
            # Could not determine the peer. Allowed, because the 0600 socket
            # mode is the primary control and this check is defence in depth —
            # but audited, so a platform where it never works is visible
            # rather than silently absent.
            self.audit.write("service_peer_unknown")
            return True

        if uid != os.getuid():
            self.audit.write("service_peer_refused", peer_uid=uid,
                             expected_uid=os.getuid())
            return False
        return True

    # -- connection ------------------------------------------------------

    def _send_event(self, connection_id: int, event: "ev.Event") -> None:
        """Push one event frame to a subscriber.

        Takes the connection's write lock because the serve thread may be
        writing a reply at the same moment. Interleaved writes would produce a
        frame that is neither, and the client would desynchronise for the rest
        of the connection.
        """
        entry = self._streams.get(connection_id)
        if entry is None:
            raise ConnectionError("connection has no stream")
        stream, lock = entry
        with lock:
            stream.write(encode(event.to_wire()))
            stream.flush()

    def _serve(self, connection: socket.socket, connection_id: int) -> None:
        stream = connection.makefile("rwb")
        write_lock = threading.Lock()
        self._streams[connection_id] = (stream, write_lock)
        try:
            for line in stream:
                if not line.strip():
                    continue
                try:
                    request = decode(line)
                    reply = self._handle(request, connection_id)
                except ProtocolError as exc:
                    reply = {"error": redact(str(exc)), "kind": "protocol"}
                except Exception as exc:  # noqa: BLE001 - one bad call, not a dead service
                    reply = {"error": redact(f"{type(exc).__name__}: {exc}"),
                             "kind": "internal"}
                with write_lock:
                    stream.write(encode(reply))
                    stream.flush()
        except (BrokenPipeError, ConnectionResetError, OSError, ValueError):
            pass
        finally:
            self.bus.unsubscribe(connection_id)
            self._streams.pop(connection_id, None)
            self._connections.pop(connection_id, None)
            self._device_by_connection.pop(connection_id, None)
            dropped = self.handles.drop_connection(connection_id)
            if dropped:
                self.audit.write("handles_dropped", connection=connection_id,
                                 count=dropped)
            with contextlib.suppress(OSError):
                stream.close()
                connection.close()

    def _handle(self, request: dict[str, Any], connection_id: int) -> dict[str, Any]:
        method = request.get("method")
        params = request.get("params") or {}
        handler = getattr(self, f"_rpc_{method}", None)
        if handler is None:
            raise ProtocolError(f"unknown method {method!r}")
        # One lock, every call. This is the single-writer guarantee, not a
        # convenience: the audit chain's read-then-append must not interleave.
        with self._lock:
            return handler(params, connection_id)

    # -- methods ---------------------------------------------------------

    def _rpc_hello(self, params: dict[str, Any], connection_id: int) -> dict[str, Any]:
        device = self.device_for(connection_id)
        return {"protocol": PROTOCOL_VERSION,
                "session": self.standing.session_id,
                # Told, not asked. The client learns which device the broker
                # decided it is; there is no field here it could have filled in.
                "device": device.to_wire(),
                "roots": [str(r) for r in self.config.roots]}

    def device_for(self, connection_id: int) -> Device:
        """The device behind a connection, resolved once and remembered.

        Once per connection rather than once per call so a resolver cannot
        return different answers mid-connection — a device that changed under
        a live session would silently move which standing grants apply.
        """
        if connection_id not in self._device_by_connection:
            self._device_by_connection[connection_id] = self.devices.resolve(connection_id)
        return self._device_by_connection[connection_id]

    def _rpc_begin_turn(self, params: dict[str, Any], connection_id: int) -> dict[str, Any]:
        turn = self.turns.begin(user_present=bool(params.get("user_present", True)),
                                device=self.device_for(connection_id))
        self.bus.publish(ev.turn_started(
            turn.turn_id, user_present=turn.user_present,
            trigger=str(params.get("trigger", "unknown")),
        ))
        return {"turn_id": turn.turn_id, "device": turn.device.to_wire()}

    def _rpc_end_turn(self, params: dict[str, Any], _connection: int) -> dict[str, Any]:
        turn_id = params["turn_id"]
        self.bus.publish(ev.turn_finished(turn_id,
                                          reason=str(params.get("reason", "complete"))))
        self.turns.end(turn_id)
        self.cost.forget(turn_id)
        return {"ok": True}

    def _rpc_ingest(self, params: dict[str, Any], _connection: int) -> dict[str, Any]:
        """Record untrusted content against a turn.

        The content itself is hashed and dropped; only channel, locator and
        digest are kept. The service does not become a copy of everything the
        assistant has ever read.
        """
        turn = self.turns.get(params["turn_id"])
        source = turn.ingest(
            Channel(params["channel"]), params["locator"], params.get("content", "")
        )
        return {"channel": source.channel.value, "locator": source.locator,
                "digest": source.digest}

    def _rpc_authorize(self, params: dict[str, Any], connection_id: int) -> dict[str, Any]:
        turn = self.turns.get(params["turn_id"])
        request = ToolRequest(
            tool=params["tool"],
            args=params.get("args", {}),
            origin=Origin(params.get("origin", "inferred")),
            path_args=tuple(params.get("path_args", ())),
            writes=bool(params.get("writes", False)),
            tainted_args=frozenset(params.get("tainted_args", ())),
        )
        try:
            grant = self.broker.authorize(request, turn)
        except KillSwitchEngaged as exc:
            self.handles.revoke_all()
            return Verdict(granted=False, halted=True,
                           denied_reason=str(exc), denied_rule="killswitch").to_wire()
        except ApprovalRequired as exc:
            self._pending[(turn.turn_id, exc.prompt.args_digest)] = exc.prompt
            wire = PromptWire.from_prompt(exc.prompt)
            # Emitted here, from the broker's own prompt. This is the only
            # place an approval_pending event is created; `_rpc_publish`
            # refuses the kind outright.
            self.bus.publish(ev.approval_pending(turn.turn_id, wire))
            return Verdict(granted=False, prompt=wire).to_wire()
        except Denied as exc:
            return Verdict(granted=False, denied_reason=str(exc),
                           denied_rule=exc.rule or "").to_wire()

        handle = self.handles.issue(grant, connection_id)
        return Verdict(granted=True, handle=handle, tier=grant.tier.value,
                       rule=grant.rule, via=grant.via).to_wire()

    def _rpc_redeem(self, params: dict[str, Any], connection_id: int) -> dict[str, Any]:
        """Exchange a handle for the resolved arguments. Single-use."""
        try:
            grant = self.handles.redeem(params["handle"], connection_id)
        except RedemptionError as exc:
            self.audit.write("redemption_refused", connection=connection_id,
                             reason=exc.audit_reason)
            # The client is told only that it failed. `str(exc)` is generic by
            # construction and carries no handle — see handles.py.
            raise ProtocolError(str(exc)) from None

        # The kill switch is re-checked at redemption, not only at
        # authorization. Between the two the user may have hit it, and a
        # handle issued before a halt must not still open a file after it.
        state = self.killswitch.state()
        if state.engaged:
            self.handles.revoke_all()
            self.audit.write("redemption_halted", connection=connection_id,
                             tool=grant.tool)
            raise ProtocolError("halted")

        args = grant.consume()
        self.audit.write("redeemed", tool=grant.tool, connection=connection_id,
                         grant=grant.grant_id, tier=grant.tier.value)
        return {
            "tool": grant.tool, "tier": grant.tier.value, "rule": grant.rule,
            "grant_id": grant.grant_id, "turn_id": grant.turn_id,
            "resolved_args": args,
            "path_facts": {
                name: {"original": facts.original,
                       "resolved": str(facts.resolved),
                       "tail_exists": facts.tail_exists}
                for name, facts in grant.path_facts.items()
            },
        }

    def _rpc_approve(self, params: dict[str, Any], _connection: int) -> dict[str, Any]:
        """Record consent for a prompt this service issued.

        The prompt is reconstructed from *service-side* state, not from what
        the client sent: the client names a turn and an argument digest, and
        the service checks that digest against a prompt it actually produced.
        A client cannot approve a prompt that was never shown, and cannot
        approve different arguments than the ones in it.
        """
        turn = self.turns.get(params["turn_id"])
        digest = params["args_digest"]
        prompt = self._pending.get((turn.turn_id, digest))
        if prompt is None:
            raise ProtocolError(
                "no prompt with that digest was issued for this turn; "
                "approvals are bound to a prompt the broker produced"
            )
        channel = params.get("channel", "unknown")
        self.broker.approve(prompt, turn, channel=channel,
                            device=self.device_for(_connection))
        self._pending.pop((turn.turn_id, digest), None)
        self.bus.publish(ev.approval_resolved(turn.turn_id, digest,
                                              outcome="approved", channel=channel))
        return {"ok": True, "channel": channel}

    def _rpc_add_standing_grant(self, params: dict[str, Any],
                                connection_id: int) -> dict[str, Any]:
        authority = Authority(params.get("authority", "manual"))
        grant = self.standing.add(
            params["tool"], reason=params["reason"],
            path_prefix=Path(params["path_prefix"]) if params.get("path_prefix") else None,
            authority=authority,
            # The device the request arrived on, not the session's. A grant
            # belongs where it was made.
            device=self.device_for(connection_id),
        )
        return {"describe": grant.describe()}

    # -- memory ----------------------------------------------------------
    #
    # Both methods go through `authorize` first. `memory.write` and
    # `memory.recall` are tools like any other and `policy.toml` gives them a
    # tier, so "does a human get asked about this" is answered by the same
    # machinery that answers it for `fs.write`. Admission runs afterwards and
    # answers a different question — see memory.py.

    def _rpc_memory_write(self, params: dict[str, Any], connection_id: int) -> dict[str, Any]:
        turn = self.turns.get(params["turn_id"])
        tier = str(params.get("tier", WORKING))
        key = str(params["key"])
        content = str(params["content"])
        origin = Origin(params.get("origin", "inferred"))

        # The tool call is authorized on the key and a digest, never on the
        # content. An approval prompt that quoted the whole body would put the
        # content on screen and — through PromptWire — into every subscriber's
        # event stream, which is a disclosure surface the store is otherwise
        # closed against.
        verdict = self._authorize_internal(
            tool="memory.write", turn=turn, origin=origin,
            args={"key": key, "tier": tier,
                  "bytes": len(content), "digest": mem_digest(content)},
            connection_id=connection_id,
        )
        if verdict is not None:
            return verdict

        try:
            record = self.memory.write(key, content, tier=tier, turn=turn,
                                       origin=origin)
        except Denied as exc:
            return Verdict(granted=False, denied_reason=str(exc),
                           denied_rule=exc.rule or "memory.refused").to_wire()
        return {"granted": True, "key": record.key, "tier": record.tier,
                "record_id": record.record_id, "entry": record.entry}

    def _rpc_memory_recall(self, params: dict[str, Any], connection_id: int) -> dict[str, Any]:
        """Recall, resolve, readmit, return.

        `Recalled.read(turn)` is called here rather than being left to the
        client, because the client is on the other side of a socket and
        `Recalled` does not cross it. What crosses is text that has already
        had its provenance readmitted into the turn — so by the time a client
        holds the content, the turn it belongs to is already tainted if the
        record's chain says it should be.
        """
        turn = self.turns.get(params["turn_id"])
        verdict = self._authorize_internal(
            tool="memory.recall", turn=turn,
            origin=Origin(params.get("origin", "inferred")),
            args={"key": params.get("key"), "contains": params.get("contains"),
                  "tier": params.get("tier")},
            connection_id=connection_id,
        )
        if verdict is not None:
            return verdict

        found = self.memory.recall(
            key=params.get("key"), contains=params.get("contains"),
            tier=params.get("tier"), limit=int(params.get("limit", 10)),
        )
        records = []
        for recalled in found:
            records.append({
                "key": recalled.key,
                "tier": recalled.tier,
                "content": recalled.read(turn),      # readmits; see memory.py
                "tainted": recalled.provenance.tainted,
                "suspect": recalled.suspect,
                "provenance": recalled.provenance.describe(),
                "entry": recalled.provenance.entry,
            })
        self.audit.write("memory_recall", turn=turn.turn_id,
                         key=params.get("key"), contains=params.get("contains"),
                         found=len(records),
                         tainted=any(r["tainted"] for r in records) or None,
                         suspect=[r["key"] for r in records if r["suspect"]] or None)
        return {"granted": True, "records": records}

    def _rpc_memory_forget(self, params: dict[str, Any], connection_id: int) -> dict[str, Any]:
        turn = self.turns.get(params["turn_id"])
        verdict = self._authorize_internal(
            tool="memory.forget", turn=turn,
            origin=Origin(params.get("origin", "inferred")),
            args={"key": str(params["key"])},
            connection_id=connection_id,
        )
        if verdict is not None:
            return verdict
        return {"granted": True,
                "forgotten": self.memory.forget(str(params["key"]), turn=turn)}

    def _session_detached(self, reason: str) -> None:
        """The attendance latch tripped. Working memory goes with the session.

        Same one-way latch as standing grants and the same argument: coming
        back to the keyboard is a new session, not a resumed one. The durable
        tier is untouched, which is the difference between the tiers stated as
        behaviour rather than as a docstring.
        """
        self.memory.clear_working(reason)

    def _rpc_memory_status(self, params: dict[str, Any], _connection: int) -> dict[str, Any]:
        return {**self.memory.stats(),
                "suspect": [key for key, _ in self.memory.integrity()]}

    def _authorize_internal(
        self, *, tool: str, turn: TurnContext, origin: Origin,
        args: dict[str, Any], connection_id: int,
    ) -> dict[str, Any] | None:
        """Run a service-owned action through the broker.

        Returns a wire verdict to send back, or None when the call may
        proceed. The grant is issued and immediately consumed here rather than
        handed out as a handle: nothing leaves the service for these, so there
        is no executor on the far side to hold a capability.
        """
        request = ToolRequest(tool=tool, args={k: v for k, v in args.items()
                                               if v is not None},
                              origin=origin)
        try:
            grant = self.broker.authorize(request, turn)
        except KillSwitchEngaged as exc:
            self.handles.revoke_all()
            return Verdict(granted=False, halted=True, denied_reason=str(exc),
                           denied_rule="killswitch").to_wire()
        except ApprovalRequired as exc:
            self._pending[(turn.turn_id, exc.prompt.args_digest)] = exc.prompt
            wire = PromptWire.from_prompt(exc.prompt)
            self.bus.publish(ev.approval_pending(turn.turn_id, wire))
            return Verdict(granted=False, prompt=wire).to_wire()
        except Denied as exc:
            return Verdict(granted=False, denied_reason=str(exc),
                           denied_rule=exc.rule or "").to_wire()
        grant.consume()
        return None

    def _rpc_subscribe(self, params: dict[str, Any], connection_id: int) -> dict[str, Any]:
        """Turn this connection into an event stream.

        Subscribing is not authorization for anything. A subscriber sees what
        the assistant is doing; it cannot cause anything to happen except
        through the same `authorize`/`approve` calls every other client uses.
        """
        connection = self._connections.get(connection_id)
        if connection is None:
            raise ProtocolError("cannot subscribe: connection is not registered")

        def sink(event: ev.Event) -> None:
            self._send_event(connection_id, event)

        self.bus.subscribe(connection_id, sink)
        return {"subscribed": True, "session": self.standing.session_id}

    def _rpc_publish(self, params: dict[str, Any], _connection: int) -> dict[str, Any]:
        """Let a client announce something the broker cannot observe.

        The voice process knows what the transcript says and what the model is
        doing; the broker does not. So those events come from the client — and
        because they do, they are **display-only**. Nothing here reaches a
        policy decision, and the one event class that must not be
        client-authored, `approval_pending`, is refused: only the broker emits
        that, from a prompt it produced. See events.py.
        """
        kind = ev.EventKind(params["kind"])
        if kind in (ev.EventKind.APPROVAL_PENDING, ev.EventKind.APPROVAL_RESOLVED,
                    ev.EventKind.HALTED):
            raise ProtocolError(
                f"{kind.value} is broker-originated; a client cannot publish it"
            )
        turn_id = params.get("turn_id", "")
        if kind is not ev.EventKind.WAKE_REQUESTED:
            # A wake request precedes any turn — that is the point of it.
            # Everything else must name a turn that exists, so a client cannot
            # decorate the overlay with events about turns nobody started.
            self.turns.get(turn_id)
        delivered = self.bus.publish(
            ev.Event(kind, turn_id, payload=dict(params.get("payload") or {}))
        )
        return {"delivered": delivered}

    def _rpc_report_usage(self, params: dict[str, Any], _connection: int) -> dict[str, Any]:
        turn_id = params["turn_id"]
        self.turns.get(turn_id)
        usage = Usage(
            input_tokens=int(params.get("input_tokens", 0)),
            output_tokens=int(params.get("output_tokens", 0)),
            cached_input_tokens=int(params.get("cached_input_tokens", 0)),
        )
        total, dollars = self.cost.add(turn_id, usage)
        self.bus.publish(ev.cost_event(turn_id, total, dollars,
                                       self.cost.session_total()))
        return {"turn_dollars": dollars, "session_dollars": self.cost.session_total()}

    def _rpc_status(self, params: dict[str, Any], _connection: int) -> dict[str, Any]:
        return {
            "session": self.standing.session_id,
            "attended": self.standing.attended,
            "standing_grants": len(self.standing.active()),
            "live_turns": len(self.turns),
            "live_handles": len(self.handles),
            "handles_issued": self.handles.issued,
            "handles_redeemed": self.handles.redeemed,
            "handles_refused": self.handles.refused,
            "killswitch": self.killswitch.state().describe(),
            "subscribers": len(self.bus),
            "session_dollars": self.cost.session_total(),
        }

