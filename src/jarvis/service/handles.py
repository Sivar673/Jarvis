"""Handles: what replaced the type system when the broker crossed a wire.

In-process, holding a `Grant` *was* the authorization. `Broker.authorize` was
the only constructor, so a value of that type could not exist without a policy
decision having produced it. That is a strong property and it is the reason
Phase 1 could say "forgot to check permissions" was a type error.

Serialization destroys it completely. A `Grant` on the wire is a JSON object,
and a client that can write `{"tier": "auto", "resolved_args": {...}}` can
write any authorization it likes. Nothing about the bytes proves provenance.

So the grant does not travel. It stays in this table, and what travels is a
handle to it — an opaque 128-bit string that means nothing on its own. The
executor redeems the handle to obtain the resolved arguments, and redemption
is where the checks live.

## Three properties, three different attacks

**Unguessable.** 128 bits from `secrets`. This is the least interesting of the
three; nobody brute-forces a socket.

**Connection-bound.** A handle is redeemable only on the connection that
requested it. This is the one that matters, because the realistic attack on a
bearer token is theft, not guessing — and everything on this machine runs as
the same uid, so "another process got hold of it" is not far-fetched. Binding
makes a stolen handle inert.

**Single-use.** Redemption consumes. A replayed handle is dead, which
preserves the one-shot property `Grant.consume()` had in-process.

## Expiry

Handles inherit `GRANT_TTL_SECONDS`. An unredeemed handle is swept, so a
client that authorizes and then crashes does not leave a live authorization
sitting in memory for the life of the service.

## Why refusals here say so little

A redemption failure reports *that* it failed and not which of the four
reasons applied, and never quotes the handle. Both are deliberate. The
distinction between "wrong connection" and "already used" is an oracle for
whoever is probing, and the handle itself must never reach a log or an error
string because Phase 2's ingest chokepoint feeds error strings to the model.
The service's own audit record carries the real reason.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Any

from jarvis.service.protocol import new_handle


@dataclass
class Held:
    handle: str
    grant: Any
    """The real `Grant`. Never leaves this process."""

    connection_id: int
    expires_at: float
    redeemed: bool = False


class RedemptionError(Exception):
    """Redemption refused. Carries a client-safe message and an audit reason.

    Two messages on purpose: `str(exc)` is what the client is told and is
    deliberately uninformative, while `.audit_reason` is what gets logged.
    """

    def __init__(self, audit_reason: str):
        super().__init__("handle is not redeemable")
        self.audit_reason = audit_reason


class HandleTable:
    """Broker-side store of live authorizations. Thread-safe."""

    def __init__(self, ttl: float):
        self._ttl = ttl
        self._held: dict[str, Held] = {}
        self._lock = threading.Lock()
        self.issued = 0
        self.redeemed = 0
        self.refused = 0

    def issue(self, grant: Any, connection_id: int) -> str:
        handle = new_handle()
        with self._lock:
            self._sweep_locked()
            self._held[handle] = Held(
                handle=handle, grant=grant, connection_id=connection_id,
                expires_at=time.time() + self._ttl,
            )
            self.issued += 1
        return handle

    def redeem(self, handle: str, connection_id: int) -> Any:
        with self._lock:
            self._sweep_locked()
            held = self._held.get(handle)
            if held is None:
                self.refused += 1
                raise RedemptionError("unknown or expired handle")
            if held.connection_id != connection_id:
                # Do not delete it: the legitimate owner may still redeem.
                # Deleting on a wrong-connection attempt would make theft a
                # denial-of-service even when it fails.
                self.refused += 1
                raise RedemptionError(
                    f"handle issued to connection {held.connection_id}, "
                    f"redeemed from {connection_id}"
                )
            if held.redeemed:
                self.refused += 1
                raise RedemptionError("handle already redeemed")
            if time.time() > held.expires_at:
                self.refused += 1
                raise RedemptionError("handle expired")

            # Marked, not deleted. A deleted handle is indistinguishable from
            # one that never existed, and those two mean very different things
            # in an audit log: "unknown handle" is noise, "already redeemed"
            # is something that got hold of a real one. The tombstone is
            # reaped by the expiry sweep, so memory stays bounded by the TTL,
            # and it is held in memory only — never logged.
            held.redeemed = True
            self.redeemed += 1
            return held.grant

    def drop_connection(self, connection_id: int) -> int:
        """Invalidate everything a departing connection held.

        A handle outliving its connection is an authorization nobody is going
        to use and everybody could. Returns how many were dropped.
        """
        with self._lock:
            doomed = [h for h, held in self._held.items()
                      if held.connection_id == connection_id]
            for handle in doomed:
                del self._held[handle]
            return len(doomed)

    def revoke_all(self) -> int:
        """Used by the kill switch. Live handles are live authorizations."""
        with self._lock:
            count = len(self._held)
            self._held.clear()
            return count

    def _sweep_locked(self) -> None:
        now = time.time()
        for handle in [h for h, held in self._held.items() if now > held.expires_at]:
            del self._held[handle]

    def __len__(self) -> int:
        """Live authorizations only.

        Redeemed tombstones are still in the dict until the sweep reaps them,
        but they authorize nothing, and a count that included them would make
        "how many open authorizations are there" the wrong number.
        """
        now = time.time()
        with self._lock:
            return sum(1 for h in self._held.values()
                       if not h.redeemed and now <= h.expires_at)
