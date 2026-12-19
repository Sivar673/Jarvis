"""The Apple Watch app.

Swift is not run by this suite, so these tests check the things that break
silently: a target that cannot be built, a relay nobody starts, and a
disconnect that does not reach the wrist.

The Swift itself is type-checked against the real watchOS SDK — see
`test_the_watch_sources_type_check` below, which is skipped where no SDK is
installed rather than passing vacuously.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

IOS = Path(__file__).resolve().parent.parent / "ios"


def read(name: str) -> str:
    return (IOS / name).read_text()


# -- the target ------------------------------------------------------------

def test_the_watch_bundle_id_is_the_phones_plus_watchkitapp():
    """watchOS requires exactly this relationship.

    Get it wrong and the app builds, installs, and never appears on the
    watch — with no error that says why.
    """
    yaml = pytest.importorskip("yaml")
    spec = yaml.safe_load(read("project.yml"))

    phone = spec["targets"]["Jarvis"]["settings"]["base"]["PRODUCT_BUNDLE_IDENTIFIER"]
    watch = spec["targets"]["JarvisWatch"]["settings"]["base"]["PRODUCT_BUNDLE_IDENTIFIER"]
    companion = spec["targets"]["JarvisWatch"]["info"]["properties"][
        "WKCompanionAppBundleIdentifier"]

    assert watch == f"{phone}.watchkitapp"
    assert companion == phone


def test_the_watch_shares_the_arc_and_the_client_rather_than_copying_them():
    yaml = pytest.importorskip("yaml")
    spec = yaml.safe_load(read("project.yml"))
    sources = [s["path"] for s in spec["targets"]["JarvisWatch"]["sources"]]
    assert "Jarvis/ArcCoreView.swift" in sources
    assert "Jarvis/JarvisClient.swift" in sources


# -- the relay -------------------------------------------------------------

def test_the_relay_is_actually_started():
    """A relay nobody starts is the same dead code as a router nobody calls.

    That exact mistake shipped in this project once already; see the router
    wiring commit.
    """
    assert "PhoneRelay.shared.start()" in read("Jarvis/JarvisApp.swift")


def test_pairing_the_phone_pairs_the_watch():
    """Nobody should type a URL and a token on a watch."""
    assert "PhoneRelay.shared.sharePairing" in read("Jarvis/JarvisSession.swift")


def test_unpairing_the_phone_reaches_the_watch():
    """The bug this pins.

    `clearPairing` pushes an empty URL. The watch's `adopt` parses the URL
    before deciding anything, so an empty string was rejected by the guard
    and the watch quietly kept a live token for a Mac the user believed
    they had disconnected.
    """
    session = read("Jarvis/JarvisSession.swift")
    watch = read("JarvisWatch/WatchSession.swift")

    assert "PhoneRelay.shared.clearPairing()" in session
    assert "if text.isEmpty {" in watch, "the watch ignores an unpair"
    assert "Pairing.forget()" in watch


# -- what a watch is allowed to do ----------------------------------------

def test_the_watch_never_approves_anything():
    """A confirm-tier decision on a two-inch screen, usually glanced at
    while walking, about sending mail or running a shell command.

    The watch reports where the decision is waiting and stops.
    """
    watch = read("JarvisWatch/WatchSession.swift")
    assert "approvalNeeded" in watch
    assert "Waiting for your approval on the Mac" in watch
    for forbidden in ("approve(", "grant(", "/api/approve"):
        assert forbidden not in watch, f"the watch can {forbidden}"


def test_the_watch_tries_the_direct_path_before_waking_the_phone():
    """Order matters: on a LAN the direct path answers in a fraction of
    the time it takes to wake an app on another device."""
    watch = read("JarvisWatch/WatchSession.swift")
    direct = watch.index("askDirectly(question, pairing: pairing)")
    relay = watch.index("await askViaPhone(question)\n    }")
    assert direct < relay


def test_the_reason_the_phone_path_exists_is_written_down():
    """Tailscale has no watchOS app. Without that sentence the relay looks
    like redundant complexity and someone deletes it."""
    assert "no watchOS app" in read("JarvisWatch/WatchSession.swift")


# -- the Swift itself ------------------------------------------------------

@pytest.mark.skipif(not shutil.which("xcrun"), reason="no Xcode toolchain")
def test_the_watch_sources_type_check():
    sdk = subprocess.run(["xcrun", "--sdk", "watchsimulator", "--show-sdk-path"],
                         capture_output=True, text=True, shell=False)
    if sdk.returncode != 0 or not sdk.stdout.strip():
        pytest.skip("no watchOS SDK installed")

    sources = sorted(str(p) for p in (IOS / "JarvisWatch").glob("*.swift"))
    sources += [str(IOS / "Jarvis" / "ArcCoreView.swift"),
                str(IOS / "Jarvis" / "JarvisClient.swift")]
    done = subprocess.run(
        ["xcrun", "swiftc", "-typecheck", "-sdk", sdk.stdout.strip(),
         "-target", "arm64-apple-watchos10.0-simulator", *sources],
        capture_output=True, text=True, shell=False, timeout=300)
    assert done.returncode == 0, done.stderr[-2000:]


# -- the in-app setup guide ------------------------------------------------

def test_the_setup_guide_is_actually_presented():
    """Third time this session that writing a view is not showing it.

    The router was never called, the relay was never started. A guide
    nobody can open is the same bug wearing a different hat.
    """
    app = read("Jarvis/JarvisApp.swift")
    assert "SetupGuideView()" in app
    assert "showingSetup" in app


def test_the_guide_admits_what_it_cannot_check():
    """iOS exposes no way to ask whether a Vocal Shortcut exists, whether
    the Action button is bound, or whether a Back Tap is set.

    Claiming to know would be worse than admitting it: a tick that means
    nothing is worse than no tick, because the user stops looking.
    """
    guide = read("Jarvis/SetupGuide.swift")
    assert "not checked — tick when done" in guide
    assert "iOS does not let" in guide

    # The three unknowable ones must carry done: nil, not a guess.
    for unknowable in ("vocal", "action", "backtap"):
        block = guide.split(f'id: "{unknowable}"')[1].split("SetupStep(")[0]
        assert "done: nil" in block, f"{unknowable} claims to know"


def test_the_checkable_rows_probe_something_real():
    """A row marked `checked` must read live state, not a remembered tick."""
    session = read("Jarvis/JarvisSession.swift")
    assert "AVAudioApplication.shared.recordPermission" in session, \
        "microphone state is remembered rather than read"
    assert "func refreshSetupState()" in session
    assert "isWatchAppInstalled" in read("Jarvis/PhoneRelay.swift")


def test_reachability_is_not_computed_in_a_swiftui_body():
    """A body is re-evaluated whenever anything observable changes. A
    network request there is a request per redraw."""
    session = read("Jarvis/JarvisSession.swift")
    assert "private(set) var macReachable = false" in session, \
        "macReachable looks computed; it must be refreshed deliberately"
