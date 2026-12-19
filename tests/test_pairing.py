"""Where the phone is told to reach the Mac.

The failure that matters is printing a tailnet URL that nothing answers:
Tailscale installed but stopped reports no address, and a link that fails
later and on the phone is worse than a LAN link that works now.
"""

from __future__ import annotations

from jarvis import pairing
from jarvis.pairing import Address, advice, app_link, best_address, pairing_link


def test_a_tailnet_address_is_preferred(monkeypatch):
    monkeypatch.setattr(pairing, "tailscale_address",
                        lambda: Address("mac.tail1234.ts.net", "tailnet"))
    monkeypatch.setattr(pairing, "lan_address",
                        lambda: Address("192.168.1.9", "lan"))
    assert best_address().kind == "tailnet"


def test_tailscale_installed_but_down_falls_back_to_the_lan(monkeypatch):
    """A stopped Tailscale reports nothing; it must not win anyway."""
    monkeypatch.setattr(pairing, "_tailscale_binary", lambda: "/fake/tailscale")
    monkeypatch.setattr(pairing, "_run", lambda args: "")
    assert pairing.tailscale_address() is None

    monkeypatch.setattr(pairing, "lan_address",
                        lambda: Address("192.168.1.9", "lan"))
    assert best_address().kind == "lan"


def test_no_network_at_all_is_loopback(monkeypatch):
    monkeypatch.setattr(pairing, "tailscale_address", lambda: None)
    monkeypatch.setattr(pairing, "lan_address", lambda: None)
    found = best_address()
    assert found.kind == "loopback" and found.host == "127.0.0.1"


def test_the_links_carry_the_token_and_the_host():
    address = Address("mac.tail1234.ts.net", "tailnet")
    assert pairing_link(address, 8765, "T0K") == \
        "http://mac.tail1234.ts.net:8765/?token=T0K"
    deep = app_link(address, 8765, "T0K")
    assert deep.startswith("jarvis://pair?url=")
    assert "token=T0K" in deep


def test_a_lan_address_is_told_not_to_forward_a_port():
    """The advice is the point: a forwarded port puts a shell behind one
    guessable string on the public internet."""
    words = " ".join(advice(Address("192.168.1.9", "lan"))).lower()
    assert "tailscale" in words
    assert "forward" in words


def test_a_tailnet_address_is_not_told_to_install_tailscale():
    words = " ".join(advice(Address("mac.tail1234.ts.net", "tailnet"))).lower()
    assert "install tailscale" not in words
    assert "anywhere" in words


def test_only_a_tailnet_address_claims_to_work_anywhere():
    assert Address("x", "tailnet").reachable_anywhere
    assert not Address("x", "lan").reachable_anywhere
    assert not Address("x", "loopback").reachable_anywhere


def test_a_broken_tailscale_binary_does_not_raise(monkeypatch):
    """Any subprocess failure is an absent Tailscale, never a crash."""
    monkeypatch.setattr(pairing, "_tailscale_binary", lambda: "/bin/false")
    assert pairing.tailscale_address() is None


# -- the secrets file ------------------------------------------------------

def test_settings_are_not_world_readable_even_when_the_file_already_exists(tmp_path):
    """`os.open`'s mode applies at creation only.

    A settings.json checked out by git arrives 0644 and keeps it, while
    holding an access token and a provider API key. This one did.
    """
    import os
    import stat

    from jarvis.settings import Settings

    path = tmp_path / "settings.json"
    path.write_text("{}")
    os.chmod(path, 0o644)

    settings = Settings.load(path)
    settings.access_token = "not-a-real-token"
    settings.save()

    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600


def test_the_secrets_file_is_not_tracked_by_git():
    """It holds the access token and the provider API key.

    Tracked, the first `git add -A` after pasting an API key commits it.
    """
    import subprocess
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    tracked = subprocess.run(
        ["git", "ls-files", "settings.json"],
        capture_output=True, text=True, cwd=root).stdout.strip()
    assert tracked == "", "settings.json is tracked; it holds secrets"
