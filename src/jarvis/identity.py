"""Device identity, proven rather than inferred.

Phase 4 keyed device identity to the transport: a unix socket means same
machine, therefore the host. That was sound for exactly as long as there was
one machine, and it is worth being precise about why it stops being sound
rather than just replacing it — **transport tells you where a connection came
from, not what it is.** On localhost those coincide, because "arrived on a
0600 unix socket" and "is this user on this machine" are the same fact. On a
LAN they come apart completely: a TCP connection from 192.168.1.40 tells you
an address, and an address is not an identity.

That gap matters because Phase 4 made device identity gate standing grants. An
unauthenticated device claim means grant scoping is decoration — you can write
`session@device` all you like, but if the device half is whatever the client
said, a phone can spend the laptop's grants by asserting it is the laptop.

So: **each device holds an Ed25519 keypair, and identity is whichever public
key verifies a signature over a challenge the host chose.**

## What happened to "no protocol field a client can fill in"

Phase 4's property was literal — there was no device field anywhere in the
protocol, so there was nothing to lie in. That property cannot survive
authentication, because proving who you are requires saying something. It is
replaced, and the replacement is weaker in form and equal in substance:

    Phase 4   no field exists, so a client cannot claim a device.
    Phase 5   a client may claim any device it likes. The claim selects which
              public key its signature must verify under, and nothing else.

A client naming another device's id does not get that device's identity; it
gets a verification against a key it does not hold, which fails. The claim can
only ever make authentication *harder* for the claimant, never easier, and
that is the property to check when reading `Authenticator.prove` — not "is
there a field" but "can the field's value improve the outcome for whoever set
it".

This is a real weakening in one respect and it should be said plainly: Phase 4
could not be attacked by a compromised *client*, only by a compromised host.
Phase 5 can be attacked by anyone who steals a device's private key, which is
a file on that device. Keys at rest are the new soft spot, and the answer —
OS keychain, a TPM, a hardware token — is not implemented. See README.

## Per-connection, not per-message

Proof happens once, at connection setup, and the proven identity is pinned to
the connection for its lifetime. The alternative — signing every message — was
considered and rejected:

  * It buys nothing against the attacker who matters. A per-message signature
    defends against someone who can inject into an established connection; if
    they can do that they can also read it, and the interesting attacks here
    are theft of a key or of a whole session, neither of which per-message
    signing addresses.
  * It costs a signature on every `authorize`, which is the hot path the whole
    system funnels through, and makes the audit log's timing depend on crypto.
  * It creates a second, per-message identity that can disagree with the
    connection's. Two answers to "which device is this" is exactly the failure
    Phase 3 spent a whole step removing for taint.

The honest cost of per-connection: a connection that is hijacked after the
handshake keeps its identity. That is a TLS problem, not an identity problem,
and it is why `channel_binding` exists below — the challenge binds to whatever
the transport can prove about itself, so a relayed handshake fails when the
transport can distinguish the two ends. Without TLS there is nothing to bind
to and a network attacker can relay the handshake to the real device and
forward its answer. **That relay is open until Step 1's transport lands**, and
it is stated here rather than discovered later.

## Enrollment is never implicit

There is no code path where connecting enrolls. A device that presents an
unknown key is refused, full stop — not enrolled-on-first-use, not
trusted-until-revoked. Enrollment is a confirm-tier action taken *from an
already-enrolled, attended device*, which means the machinery that already
decides "does a human get asked about this" decides it here too.

The bootstrap problem — the first device, when there is nothing to approve
from — is solved the only way it can be: an attended act at the host console,
refused once any device exists. One `--bootstrap`, ever.
"""

from __future__ import annotations

import json
import os
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from jarvis.device import UNKNOWN, Device
from jarvis.errors import Denied

CHALLENGE_BYTES = 32
CHALLENGE_TTL_SECONDS = 30.0
"""How long a challenge stays answerable.

Short because there is no legitimate reason for a handshake to take longer,
and a challenge that lingers is a challenge that can be answered by whoever
picks it up later."""

DOMAIN = b"jarvis-device-auth-v1\x00"
"""Domain separation. A signature produced for this protocol must not be
verifiable as a signature for anything else the same key ever signs — and a
future protocol version must not accept v1 signatures. Prefixed to every
signed message, so the version is inside the signature rather than beside it."""


class EnrollmentError(Denied):
    """Enrollment refused. A `Denied` so existing callers handle it."""

    def __init__(self, message: str, *, rule: str):
        super().__init__(message, rule=rule)


class AuthenticationError(Denied):
    """A connection failed to prove a device identity."""

    def __init__(self, message: str, *, rule: str):
        super().__init__(message, rule=rule)


def device_id_for(public_key: bytes) -> str:
    """A device's id *is* its public key, addressed by fingerprint.

    Deriving the id from the key rather than assigning one means an id cannot
    be transferred between keys. Two devices with the same id would have to
    have the same key, at which point they are one device.
    """
    import hashlib

    return hashlib.sha256(DOMAIN + public_key).hexdigest()[:16]


def signing_payload(nonce: bytes, connection_id: int, channel_binding: bytes) -> bytes:
    """Exactly what a device signs. One function, both sides.

    Includes the connection id and the channel binding so a signature is good
    for one handshake on one connection and nothing else. `len`-prefixed rather
    than concatenated, because `a||b` is ambiguous and an ambiguous signed
    message is how you get a signature that means two things.
    """
    parts = [DOMAIN, nonce, str(connection_id).encode(), channel_binding]
    return b"".join(len(part).to_bytes(4, "big") + part for part in parts)


# -- the private half, held by a device ----------------------------------


@dataclass(frozen=True)
class DeviceKey:
    """A device's own keypair. Lives on that device and nowhere else."""

    private: Ed25519PrivateKey
    kind: str
    label: str

    @property
    def public_bytes(self) -> bytes:
        return self.private.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )

    @property
    def device(self) -> Device:
        return Device(id=device_id_for(self.public_bytes), kind=self.kind,
                      label=self.label)

    def sign(self, nonce: bytes, connection_id: int, channel_binding: bytes) -> bytes:
        return self.private.sign(
            signing_payload(nonce, connection_id, channel_binding)
        )

    @staticmethod
    def generate(kind: str = "host", label: str = "") -> "DeviceKey":
        return DeviceKey(Ed25519PrivateKey.generate(), kind=kind, label=label)

    def save(self, path: Path) -> None:
        """Write the private key, 0600, with the key material created before
        anything can open it — `os.open` with the mode, not `chmod` after."""
        path.parent.mkdir(parents=True, exist_ok=True)
        blob = json.dumps({
            "kind": self.kind,
            "label": self.label,
            "private": self.private.private_bytes(
                encoding=serialization.Encoding.Raw,
                format=serialization.PrivateFormat.Raw,
                encryption_algorithm=serialization.NoEncryption(),
            ).hex(),
        })
        fd = os.open(path, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
        try:
            os.write(fd, blob.encode())
        finally:
            os.close(fd)

    @staticmethod
    def load(path: Path) -> "DeviceKey":
        raw = json.loads(path.read_text())
        return DeviceKey(
            private=Ed25519PrivateKey.from_private_bytes(bytes.fromhex(raw["private"])),
            kind=str(raw.get("kind", "unknown")),
            label=str(raw.get("label", "")),
        )

    @staticmethod
    def load_or_create(path: Path, *, kind: str, label: str) -> "DeviceKey":
        """For a client's own key. Creating one is not enrolling one — a fresh
        key is a stranger to the host until someone approves it."""
        if path.exists():
            return DeviceKey.load(path)
        key = DeviceKey.generate(kind=kind, label=label)
        key.save(path)
        return key


# -- the public half, held by the host -----------------------------------


@dataclass(frozen=True)
class Enrollment:
    """One device the host will accept, and the record of who let it in."""

    device_id: str
    public_key: bytes
    kind: str
    label: str
    enrolled_at: float
    enrolled_by: str
    """Device id of the approver, or `bootstrap` for the first one."""

    revoked_at: float | None = None
    revoked_reason: str = ""

    @property
    def active(self) -> bool:
        return self.revoked_at is None

    @property
    def device(self) -> Device:
        return Device(id=self.device_id, kind=self.kind, label=self.label)

    def to_wire(self) -> dict[str, Any]:
        return {"device_id": self.device_id, "public_key": self.public_key.hex(),
                "kind": self.kind, "label": self.label,
                "enrolled_at": self.enrolled_at, "enrolled_by": self.enrolled_by,
                "revoked_at": self.revoked_at, "revoked_reason": self.revoked_reason}

    @staticmethod
    def from_wire(raw: dict[str, Any]) -> "Enrollment":
        return Enrollment(
            device_id=str(raw["device_id"]),
            public_key=bytes.fromhex(raw["public_key"]),
            kind=str(raw.get("kind", "unknown")),
            label=str(raw.get("label", "")),
            enrolled_at=float(raw.get("enrolled_at", 0.0)),
            enrolled_by=str(raw.get("enrolled_by", "")),
            revoked_at=raw.get("revoked_at"),
            revoked_reason=str(raw.get("revoked_reason", "")),
        )


class DeviceRegistry:
    """Every device the host will accept. Public keys only.

    Append-only JSONL, replayed on load, for the same reason the memory store
    is: a revocation is an event rather than a deletion, so "when did this
    device stop being trusted, and who said so" is answerable afterwards.
    Rewriting the file to drop a device would lose exactly the record you want
    during an incident.

    Holds no secrets — a stolen copy lets an attacker learn which devices exist
    and nothing else — so it is `protected` in selfprotect rather than
    `secret`. The private keys are the sensitive half and they are not here.
    """

    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            os.close(os.open(self.path, os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600))

    # -- reading ---------------------------------------------------------

    def _replay(self) -> dict[str, Enrollment]:
        current: dict[str, Enrollment] = {}
        with self.path.open("rb") as handle:
            for raw in handle:
                if not raw.strip():
                    continue
                try:
                    payload = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                try:
                    entry = Enrollment.from_wire(payload)
                except (KeyError, TypeError, ValueError):
                    continue
                current[entry.device_id] = entry
        return current

    def all(self) -> list[Enrollment]:
        return list(self._replay().values())

    def active(self) -> list[Enrollment]:
        return [e for e in self._replay().values() if e.active]

    def get(self, device_id: str) -> Enrollment | None:
        return self._replay().get(device_id)

    def public_key(self, device_id: str) -> Ed25519PublicKey | None:
        """The key an *active* enrollment names. Revoked returns None.

        Revocation is checked here rather than at the call site so there is
        one place it can be forgotten, and it is not that one.
        """
        entry = self.get(device_id)
        if entry is None or not entry.active:
            return None
        return Ed25519PublicKey.from_public_bytes(entry.public_key)

    # -- writing ---------------------------------------------------------

    def enroll(
        self,
        public_key: bytes,
        *,
        kind: str,
        label: str,
        approved_by: Device | None = None,
        bootstrap: bool = False,
    ) -> Enrollment:
        """Add a device. Never reachable from a connection handshake.

        `approved_by` must be an enrolled, active device — the caller is
        responsible for having established that it is also *attended* and that
        a human approved, which is what makes this a confirm-tier tool rather
        than an RPC anyone can call. See `_rpc_device_enroll`.
        """
        if len(public_key) != 32:
            raise EnrollmentError(
                f"an Ed25519 public key is 32 bytes, got {len(public_key)}",
                rule="enroll.malformed_key")

        existing = self._replay()
        device_id = device_id_for(public_key)

        if bootstrap:
            # The first device, and only the first. Refused the moment any
            # enrollment exists — including a revoked one, because "revoke
            # everything then bootstrap again" would be a way to re-enter
            # without approval from anywhere.
            if existing:
                raise EnrollmentError(
                    f"bootstrap is refused: {len(existing)} device(s) have been "
                    f"enrolled already. Approve the new device from an enrolled "
                    f"one instead.",
                    rule="enroll.bootstrap_closed")
        else:
            if approved_by is None:
                raise EnrollmentError(
                    "enrolling a device requires an approving device; there is "
                    "no path where connecting is enrolling",
                    rule="enroll.no_approver")
            approver = existing.get(approved_by.id)
            if approver is None or not approver.active:
                raise EnrollmentError(
                    f"{approved_by.describe()} is not an enrolled, active device "
                    f"and cannot approve another",
                    rule="enroll.approver_not_enrolled")

        current = existing.get(device_id)
        if current is not None and current.active:
            raise EnrollmentError(
                f"device {device_id} is already enrolled",
                rule="enroll.duplicate")

        entry = Enrollment(
            device_id=device_id, public_key=public_key, kind=kind, label=label,
            enrolled_at=time.time(),
            enrolled_by="bootstrap" if bootstrap else approved_by.id,  # type: ignore[union-attr]
        )
        self._append(entry)
        return entry

    def revoke(self, device_id: str, *, reason: str) -> Enrollment:
        entry = self.get(device_id)
        if entry is None:
            raise EnrollmentError(f"no such device {device_id}",
                                  rule="revoke.unknown_device")
        if not entry.active:
            raise EnrollmentError(f"device {device_id} is already revoked",
                                  rule="revoke.already_revoked")
        revoked = Enrollment(
            device_id=entry.device_id, public_key=entry.public_key,
            kind=entry.kind, label=entry.label, enrolled_at=entry.enrolled_at,
            enrolled_by=entry.enrolled_by, revoked_at=time.time(),
            revoked_reason=reason,
        )
        self._append(revoked)
        return revoked

    def _append(self, entry: Enrollment) -> None:
        line = json.dumps(entry.to_wire(), sort_keys=True,
                          separators=(",", ":")) + "\n"
        fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, line.encode())
            os.fsync(fd)
        finally:
            os.close(fd)


# -- the handshake -------------------------------------------------------


@dataclass
class Challenge:
    nonce: bytes
    connection_id: int
    channel_binding: bytes
    issued_at: float = field(default_factory=time.time)
    answered: bool = False

    @property
    def expired(self) -> bool:
        return time.time() - self.issued_at > CHALLENGE_TTL_SECONDS

    def to_wire(self) -> dict[str, Any]:
        return {"nonce": self.nonce.hex(), "connection": self.connection_id,
                "channel_binding": self.channel_binding.hex()}


class Authenticator:
    """Issues challenges and verifies answers. Owns which device a connection is.

    The proven identity lives here, keyed by connection, and nothing else may
    write it. `BrokerService` asks; it never tells.
    """

    def __init__(self, registry: DeviceRegistry):
        self.registry = registry
        self._challenges: dict[int, Challenge] = {}
        self._proven: dict[int, Device] = {}

    def challenge(self, connection_id: int, *, channel_binding: bytes = b"") -> Challenge:
        """A fresh nonce for this connection. Replaces any outstanding one.

        Replacing rather than reusing means a client that reconnects the
        handshake cannot answer an older challenge, and means a challenge
        cannot be farmed by asking repeatedly and answering at leisure.
        """
        challenge = Challenge(nonce=secrets.token_bytes(CHALLENGE_BYTES),
                              connection_id=connection_id,
                              channel_binding=channel_binding)
        self._challenges[connection_id] = challenge
        return challenge

    def prove(self, connection_id: int, claimed_id: str, signature: bytes) -> Device:
        """Verify one answer. Returns the *proven* device or raises.

        `claimed_id` is a lookup hint and nothing more. It selects which public
        key the signature must verify under; naming another device means
        verifying against a key the caller does not hold, which fails. The
        value a client chooses here can only make its own authentication
        harder — that, not the absence of a field, is the property.
        """
        challenge = self._challenges.get(connection_id)
        if challenge is None:
            raise AuthenticationError(
                "no challenge is outstanding for this connection",
                rule="auth.no_challenge")
        if challenge.answered:
            raise AuthenticationError(
                "this challenge has already been answered",
                rule="auth.replay")
        if challenge.expired:
            raise AuthenticationError(
                f"challenge expired after {CHALLENGE_TTL_SECONDS}s",
                rule="auth.expired")

        public_key = self.registry.public_key(claimed_id)
        if public_key is None:
            # Deliberately one message for "never enrolled" and "revoked". The
            # distinction is in the audit log, where the operator can see it,
            # and not on the wire, where it would tell an attacker whether a
            # device id is worth stealing a key for.
            raise AuthenticationError(
                "device is not enrolled",
                rule="auth.not_enrolled")

        payload = signing_payload(challenge.nonce, connection_id,
                                  challenge.channel_binding)
        try:
            public_key.verify(signature, payload)
        except InvalidSignature:
            raise AuthenticationError(
                "signature does not verify for the claimed device",
                rule="auth.bad_signature") from None

        challenge.answered = True
        entry = self.registry.get(claimed_id)
        assert entry is not None                       # public_key() found it
        device = entry.device
        self._proven[connection_id] = device
        return device

    def proven(self, connection_id: int) -> Device:
        """What this connection proved. `UNKNOWN` until it proves something.

        `UNKNOWN` holds no standing grants, so a connection that skipped the
        handshake is scoped to nothing rather than to the host.
        """
        return self._proven.get(connection_id, UNKNOWN)

    def forget(self, connection_id: int) -> None:
        self._challenges.pop(connection_id, None)
        self._proven.pop(connection_id, None)

    def connections_for(self, device_id: str) -> list[int]:
        """Live connections proven to be this device. Used by revocation."""
        return [connection for connection, device in self._proven.items()
                if device.id == device_id]
