"""Which machine said yes.

The audit log has recorded the approving *channel* since Phase 3 — voice, or
overlay, or CLI — because "was this a spoken token or a click?" is the first
question anyone asks after an incident. With one machine that was the whole
question. Phase 5 adds a phone client and it stops being: "the overlay
approved it" will no longer say whether the person was at the desk or in
another building.

So the field widens to (channel, device) now, while there is one device and
the migration is free. Doing it later means a log where old records have no
device and new ones do, and a standing grant model that has to be tightened
retroactively against grants already in flight.

## Device identity comes from the transport, not from the client

A client does not get to say which device it is. Everything on this machine
runs as one uid, so a claimed device id would be worth exactly as much as a
claimed tier — which is to say nothing, and worse than nothing because it
would look authoritative in the log.

What the broker can actually observe is *how* a connection arrived:

    unix socket     same machine, peer uid checked. This is the host device,
                    and nothing else can be reached over it.
    anything else   does not exist yet. Phase 5's phone client arrives over a
                    transport that has to authenticate the device before the
                    broker will name it — a pairing key, not a header.

`DeviceResolver` is that seam. The default resolves every connection to the
host, which is correct while there is one transport, and the type exists so
Phase 5 adds a resolver rather than adding a protocol field.

## Unknown is a real value and it fails closed

`UNKNOWN` is what an in-process `TurnContext` has before anything has told it
otherwise. A standing grant cannot be issued to it and cannot be spent by it,
so the failure mode of "nobody wired the device through" is losing standing
grants, not silently sharing them.
"""

from __future__ import annotations

import hashlib
import os
import socket
from dataclasses import dataclass


@dataclass(frozen=True)
class Device:
    """One machine the assistant can be driven from."""

    id: str
    """Stable and opaque. Derived, never chosen by a client."""

    kind: str = "unknown"
    """host, phone, unknown. Coarse on purpose — it appears in prompts."""

    label: str = ""
    """For a human reading a log or a dialog: "this laptop", "Pixel"."""

    @property
    def known(self) -> bool:
        return bool(self.id)

    def describe(self) -> str:
        if not self.known:
            return "unidentified device"
        return f"{self.label or self.kind} ({self.id[:8]})"

    def to_wire(self) -> dict[str, str]:
        return {"id": self.id, "kind": self.kind, "label": self.label}

    @staticmethod
    def from_wire(raw: dict[str, str] | None) -> "Device":
        if not raw or not raw.get("id"):
            return UNKNOWN
        return Device(id=str(raw["id"]), kind=str(raw.get("kind", "unknown")),
                      label=str(raw.get("label", "")))


UNKNOWN = Device(id="", kind="unknown", label="")
"""No device has been established. Holds no standing grants, ever."""


def host() -> Device:
    """This machine.

    Hashed rather than raw so the log does not carry a hostname around, and
    salted with the uid because two accounts on one machine are two devices
    for every purpose this identity serves.
    """
    raw = f"{socket.gethostname()}:{os.getuid()}".encode()
    return Device(
        id=hashlib.sha256(raw).hexdigest()[:16],
        kind="host",
        label=socket.gethostname().split(".")[0],
    )


class DeviceResolver:
    """Names the device behind a connection. The transport's job, not the
    client's.

    The default answers "the host" for everything, which is true while the
    unix socket is the only way in. Phase 5 subclasses this rather than adding
    a device field to the protocol — the difference matters, because a field
    is something a client fills in.
    """

    def resolve(self, connection_id: int) -> Device:
        return host()
