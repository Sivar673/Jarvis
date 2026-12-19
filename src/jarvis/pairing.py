"""Where the phone should reach the Mac, and how to say so.

Rithish wants his phone talking to his Mac over "an encrypted tunnel, with
no server storing his memory." That second clause is the easy one and it is
already true: there is no Jarvis server anywhere. The phone talks to his
machine and nothing else, and if his machine is off there is nothing to
talk to. Nobody else's computer holds any of it.

The first clause is a choice between three addresses, and the choice
matters more than it looks:

  **loopback** `127.0.0.1` — the Mac only. Safe and useless to a phone.
  **LAN**      `192.168.x.x` — the phone works at home and nowhere else.
               Plain HTTP across whatever network you are on.
  **tailnet**  `100.x.x.x` or `machine.tailnet.ts.net` — works anywhere,
               WireGuard-encrypted end to end, no port forwarded and
               nothing exposed to the internet.

## Why not just forward a port

Because the token is a shared secret rather than a device identity:
whoever holds the pairing link has the access Rithish has. A forwarded port
puts that behind one guessable string on the public internet, reachable by
anything that scans — and scanners find a new open port in minutes, not
days. Tailscale makes the machine reachable *only* to his own devices, so
the token stops being the single thing standing between a stranger and a
broker that can run shell commands.

That is the actual argument, and it is why this module prefers the tailnet
loudly rather than treating the three as equivalent.

## No QR code

A QR would be nicer than typing a URL, and every library for it is a
dependency this does not otherwise need. The link is printed instead, and
on a Mac it can be AirDropped to the phone in two clicks.
"""

from __future__ import annotations

import shutil
import socket
import subprocess
from dataclasses import dataclass
from pathlib import Path

__all__ = ["Address", "best_address", "tailscale_address", "lan_address",
           "pairing_link", "advice"]

# Tailscale ships three ways on macOS and only one of them lands on PATH.
_TAILSCALE_BINARIES = (
    "tailscale",
    "/Applications/Tailscale.app/Contents/MacOS/Tailscale",
    "/usr/local/bin/tailscale",
    "/opt/homebrew/bin/tailscale",
)

_TIMEOUT = 4.0


@dataclass(frozen=True)
class Address:
    host: str
    kind: str          # "tailnet" | "lan" | "loopback"
    detail: str = ""

    @property
    def reachable_anywhere(self) -> bool:
        return self.kind == "tailnet"


def _run(args: list[str]) -> str:
    """Fixed arguments, no shell, short timeout. Empty on any failure."""
    try:
        out = subprocess.run(args, capture_output=True, text=True,
                             timeout=_TIMEOUT, shell=False, check=False)
    except (OSError, subprocess.SubprocessError):
        return ""
    return out.stdout.strip() if out.returncode == 0 else ""


def _tailscale_binary() -> str | None:
    for candidate in _TAILSCALE_BINARIES:
        if candidate.startswith("/"):
            if Path(candidate).exists():
                return candidate
        elif shutil.which(candidate):
            return shutil.which(candidate)
    return None


def tailscale_address() -> Address | None:
    """The tailnet name if Tailscale is installed *and* up.

    Installed is not enough: a stopped Tailscale reports no addresses, and
    printing a tailnet URL that nothing answers is worse than printing the
    LAN one, because the failure happens later and on the phone.
    """
    binary = _tailscale_binary()
    if not binary:
        return None

    # The DNS name is preferred over the raw 100.x address: it survives the
    # node's address changing, and it is what MagicDNS resolves on the phone.
    name = _run([binary, "status", "--json=false", "--self=true",
                 "--peers=false"])
    dns = _run([binary, "dnsname"]) if not name else ""
    ip = _run([binary, "ip", "-4"]).splitlines()
    host = (dns or "").strip().rstrip(".")
    if not host and ip:
        host = ip[0].strip()
    if not host:
        return None
    return Address(host, "tailnet", "encrypted to your devices only")


def lan_address() -> Address | None:
    """This machine's address on the network it is on now."""
    for interface in ("en0", "en1"):
        found = _run(["ipconfig", "getifaddr", interface])
        if found:
            return Address(found, "lan", "this network only")

    # No en0 (a Mac on Wi-Fi off, or a Linux host): ask the routing table
    # which address would be used to reach the internet. The socket is never
    # connected — UDP connect only picks a route.
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        probe.settimeout(0.2)
        with probe:
            probe.connect(("192.0.2.1", 9))      # TEST-NET-1, never routed
            return Address(probe.getsockname()[0], "lan", "this network only")
    except OSError:
        return None


def best_address() -> Address:
    return (tailscale_address() or lan_address()
            or Address("127.0.0.1", "loopback", "this machine only"))


def pairing_link(address: Address, port: int, token: str, *,
                 scheme: str = "http") -> str:
    return f"{scheme}://{address.host}:{port}/?token={token}"


def app_link(address: Address, port: int, token: str, *,
             scheme: str = "http") -> str:
    """The deep link the iOS app registers, for one-tap pairing."""
    return (f"jarvis://pair?url={scheme}://{address.host}:{port}"
            f"&token={token}")


def advice(address: Address) -> list[str]:
    """What to tell the user about the address they just got.

    Returned as lines rather than printed so the CLI, the web app and the
    tests all say the same thing.
    """
    if address.kind == "tailnet":
        return ["Reachable from anywhere on your tailnet, encrypted end to "
                "end.", "Nothing is exposed to the internet and no port is "
                "forwarded."]
    if address.kind == "lan":
        return [
            "This works while the phone is on the same network as the Mac.",
            "Away from home, install Tailscale on both and run this again —",
            "it will pick the tailnet address automatically.",
            "Do not forward a port instead: the token is a shared secret, "
            "not a",
            "device identity, and scanners find a new open port in minutes.",
        ]
    return ["No network address found, so this link only works on the Mac "
            "itself.",
            "Start the server with --host 0.0.0.0 to let the phone reach it."]
