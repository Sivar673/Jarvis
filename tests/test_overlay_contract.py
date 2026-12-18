"""The overlay's contract, checked statically.

The overlay is Rust and JavaScript, so most of it cannot be tested from the
Python suite. What *can* be tested is the part that matters: the rules it must
not break. These are blunt source checks, and blunt is right — each of these
is a property of a whole file, and a reviewer will not notice the one line
that breaks it three months from now.

Two rules:

  1. **Nothing from an event is inserted as markup.** Tool arguments are
     model-influenced by nature; `mail.send(to=…)` must display whatever the
     model asked for because that *is* the action. The only thing between an
     argument value and a forged dialog is that values cannot escape their
     slot.

  2. **The overlay holds no policy.** No tier logic, no local decision about
     what is allowed. If that starts accumulating, the overlay becomes a place
     where the meaning of an approval can differ from the broker's.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

OVERLAY = Path(__file__).resolve().parents[1] / "overlay"
APP_JS = OVERLAY / "src" / "app.js"
INDEX = OVERLAY / "src" / "index.html"
MAIN_RS = OVERLAY / "src-tauri" / "src" / "main.rs"
CONFIG = OVERLAY / "src-tauri" / "tauri.conf.json"


def code_only(source: str) -> str:
    """Strip comments so a rule can be stated in prose without tripping itself.

    The first version of these checks searched raw source, so the comment
    saying "never use innerHTML" failed the innerHTML test. A rule you cannot
    write down next to the code it governs is a rule that gets forgotten.
    """
    source = re.sub(r"/\*.*?\*/", "", source, flags=re.S)
    return "\n".join(
        line for line in source.splitlines()
        if not line.lstrip().startswith("//")
    )


def test_the_overlay_exists():
    for path in (APP_JS, INDEX, MAIN_RS, CONFIG):
        assert path.exists(), f"{path} is missing"


# -- rule 1: no markup injection -----------------------------------------


@pytest.mark.parametrize(
    "forbidden",
    ["innerHTML", "outerHTML", "insertAdjacentHTML", "document.write",
     "eval(", "new Function("],
)
def test_the_renderer_cannot_inject_markup(forbidden):
    """An argument value reaching any of these is a dialog the model wrote."""
    source = code_only(APP_JS.read_text())
    assert forbidden not in source, (
        f"{forbidden} in app.js — an event payload could reach it, and tool "
        f"arguments are model-influenced by construction"
    )


def test_values_go_in_through_text_content():
    """Positive control for the rule above: it is not passing because the
    renderer draws nothing."""
    source = APP_JS.read_text()
    assert source.count("textContent") >= 5


def test_the_page_has_a_content_security_policy():
    """Defence in depth. If a markup-injection bug is ever introduced, an
    inline-script CSP is what stops it becoming code execution."""
    html = INDEX.read_text()
    assert "Content-Security-Policy" in html
    assert "script-src 'self'" in html

    config = json.loads(CONFIG.read_text())
    csp = config["app"]["security"]["csp"]
    assert "script-src 'self'" in csp
    assert "unsafe-inline" not in csp
    assert "unsafe-eval" not in csp


def test_no_remote_origins_are_reachable():
    """The overlay talks to one unix socket through Rust and nothing else."""
    source = code_only(APP_JS.read_text())
    for scheme in ("http://", "https://", "ws://", "wss://"):
        assert scheme not in source, f"{scheme} in app.js"
    assert "fetch(" not in source
    assert "XMLHttpRequest" not in source


# -- rule 2: no policy in the client -------------------------------------


@pytest.mark.parametrize(
    "forbidden",
    ["Tier.", "tier ===", "tier ==", 'tier === "never"', "policy",
     "standing_grant", "grant"],
)
def test_the_overlay_makes_no_policy_decisions(forbidden):
    """It renders `prompt.tier` as a label. It must not branch on it.

    The moment the overlay decides that some tier does not need a dialog, or
    that some tool is safe, there are two policies and only one of them is
    audited.
    """
    source = code_only(APP_JS.read_text())
    assert forbidden not in source, f"policy-shaped code in app.js: {forbidden!r}"


def test_the_overlay_never_holds_a_handle():
    """Handles are capabilities. The overlay approves by digest and the broker
    looks up its own prompt — there is no reason for a renderer to hold one.

    Checked at the wire, not by grepping for the word. Two earlier versions
    of this test cried wolf — first on `handlers`, then on Tauri's own
    `app.handle()`, which is an application handle and has nothing to do with
    capabilities. A check that fires on unrelated code gets deleted, so this
    one asserts the thing that actually matters: no `handle` field crosses the
    boundary in either direction, and the overlay never redeems.
    """
    for path in (APP_JS, MAIN_RS):
        source = code_only(path.read_text())
        assert '"handle"' not in source, f'"handle" key in {path.name}'
        assert "redeem" not in source, f"{path.name} redeems a handle"


def test_approval_sends_only_a_turn_and_a_digest():
    """The overlay names a prompt; it never describes one.

    If it sent a prompt, the broker would have to trust the description — and
    a tampered overlay could then show one action and approve another.
    """
    source = APP_JS.read_text()
    match = re.search(r"pendingApproval\s*=\s*\{(.*?)\}", source, re.S)
    assert match, "could not find where the overlay records a pending approval"
    body = match.group(1)
    assert "turn_id" in body and "args_digest" in body
    for leaked in ("args:", "tool:", "reason:", "tier:"):
        assert leaked not in body, (
            f"the overlay is carrying {leaked!r} into its approve call; it "
            f"should name the prompt, not describe it"
        )


def test_the_rust_side_forwards_events_without_reshaping_them():
    source = code_only(MAIN_RS.read_text())
    assert 'app.emit("broker-event"' in source
    # A filter or rewrite here would make the overlay a place where an
    # approval's meaning can change.
    assert "serde_json::Value" in source


# -- the panel must not steal focus --------------------------------------


def test_the_window_is_configured_not_to_take_focus():
    """The overlay appears while you are typing in another application. If it
    takes key focus it eats the keystroke and moves your caret."""
    config = json.loads(CONFIG.read_text())
    window = config["app"]["windows"][0]
    assert window["focus"] is False
    assert window["decorations"] is False
    assert window["skipTaskbar"] is True
    assert window["alwaysOnTop"] is True


def test_the_app_is_an_accessory_and_a_non_activating_panel():
    """Note what this test cannot tell you, because it did not.

    An earlier version passed while the behaviour was completely broken.
    `NSWindowStyleMaskNonactivatingPanel` is only honoured on an `NSPanel`;
    Tauri makes an `NSWindow`, and setting the bit on one is not an error —
    AppKit logs "NSWindow does not support nonactivating panel styleMask
    0x80", drops the bit, and carries on. The overlay took focus, ate
    keystrokes, and every grep-the-source assertion still passed, because the
    code *tried*.

    Found by running the binary against a live broker and reading stderr. So
    what is asserted now is the class swap that makes the bit legal, and the
    read-back that turns "I set a flag" into "the flag is set" at runtime.
    """
    source = code_only(MAIN_RS.read_text())
    assert "ActivationPolicy::Accessory" in source, "the app would take a Dock icon"
    assert "NON_ACTIVATING" in source
    assert "setStyleMask" in source
    assert "object_setClass" in source and 'AnyClass::get("NSPanel")' in source, (
        "the style mask is being set on an NSWindow, where AppKit will drop it"
    )
    assert "FOCUS WARNING" in MAIN_RS.read_text(), (
        "nothing reads the style mask back; a silent rejection would look "
        "exactly like success"
    )


def test_dismissal_has_all_three_routes():
    """Completion, Esc, and focus loss after a delay."""
    source = APP_JS.read_text()
    assert "turn_finished" in source
    assert "scheduleDismiss" in source
    assert 'addEventListener("blur"' in source
    assert "Escape" in code_only(MAIN_RS.read_text()), (
        "Esc must be a global shortcut: a non-activating panel never receives "
        "ordinary key events"
    )


def test_the_renderer_can_reach_the_tauri_api_it_destructures():
    """app.js reads `window.__TAURI__` at module scope, so it must exist.

    `withGlobalTauri` defaults to **false** in Tauri v2. With it unset, the
    very first statements of app.js —

        const { invoke } = window.__TAURI__.core;
        const { listen } = window.__TAURI__.event;

    — throw `TypeError: Cannot read properties of undefined`, at module load,
    before a single event handler is registered. The renderer does not degrade;
    it never runs at all. No event is ever handled, no approval card is ever
    built, and the Approve button never exists to be clicked.

    This is how it was found: the panel was finally put on screen by hand and
    was completely empty. Nothing in this file could see it, because every
    check here reads the *source* — and the source was correct. What was wrong
    was a default in a config file the source never mentions.

    So the check has to be the join: if app.js reaches for the global, the
    config must publish it.
    """
    source = APP_JS.read_text()
    if "window.__TAURI__" not in source:
        pytest.skip("app.js no longer uses the global Tauri API")

    conf = json.loads(CONFIG.read_text())
    assert conf.get("app", {}).get("withGlobalTauri") is True, (
        "app.js destructures window.__TAURI__ at module scope, but "
        "withGlobalTauri is not enabled, so the global is undefined and the "
        "whole renderer dies on its first line"
    )


def test_showing_the_overlay_actually_puts_a_window_on_screen():
    """The renderer must be able to reveal the native window, not just a class.

    This was a real defect, found by building the overlay and watching a
    complete approval card — arguments, taint warning and all — render into a
    window that `CGWindowListCopyWindowInfo` reported as `onscreen=None`. The
    user was never told they were being asked.

    The cause: the window is created `visible: false`, and `window.show()`
    existed in exactly one place, the global-shortcut handler. So the panel
    could only ever be revealed by the user pressing the hotkey. `show()` in
    app.js is called by `wake_requested`, `turn_started` *and*
    `approval_pending`, and all three could do was remove a CSS class.

    It is the same shape as the defect the README's approval-channel section
    already records — the non-activating panel test passed for weeks while the
    overlay ate keystrokes "because the code tried". Every static check here
    passed too: the renderer *did* call `show()`. Nothing asserted that a
    window arrived.

    This is still a source check and still cannot see a pixel. What it can do
    is insist the two halves are connected, which is the half that was missing.
    """
    source = APP_JS.read_text()
    match = re.search(r"function show\(\)\s*\{(.*?)\n\}", source, re.S)
    assert match, "show() not found in app.js"
    body = match.group(1)
    assert 'invoke("present")' in body, (
        "show() removes a CSS class but never asks the native window to "
        "appear, so an approval renders into a hidden window"
    )

    rust = code_only(MAIN_RS.read_text())
    assert "fn present(" in rust, "no `present` command for show() to invoke"
    assert "window.show()" in rust


def test_every_command_the_renderer_invokes_is_registered():
    """A command JS calls and Rust does not register fails silently.

    `invoke` returns a rejected promise and app.js does not await it, so a
    missing command is invisible at runtime — which is exactly how a renderer
    can spend months believing it is showing a window.
    """
    renderer = set(re.findall(r'invoke\("([a-z_]+)"', APP_JS.read_text()))
    assert renderer, "app.js invokes nothing; this test is measuring nothing"

    rust = code_only(MAIN_RS.read_text())
    handler = re.search(r"generate_handler!\[([^\]]*)\]", rust)
    assert handler, "no generate_handler! in main.rs"
    registered = {name.strip() for name in handler.group(1).split(",")
                  if name.strip()}

    assert renderer <= registered, (
        f"app.js invokes {sorted(renderer - registered)}, which main.rs does "
        f"not register")


def test_an_approval_is_never_auto_dismissed():
    """The question must not vanish while it is being read."""
    source = APP_JS.read_text()
    match = re.search(r"function scheduleDismiss\(.*?\)\s*\{(.*?)\n\}", source, re.S)
    assert match, "scheduleDismiss not found"
    assert "if (pendingApproval) return;" in match.group(1)


# -- both triggers converge ----------------------------------------------


def test_the_hotkey_only_publishes_a_wake_request():
    """The second ingress must be thin. If the hotkey path built its own turn,
    there would be two code paths and one of them would drift."""
    source = code_only(MAIN_RS.read_text())
    assert '"wake_requested"' in source
    assert "begin_turn" not in source, (
        "the overlay is starting turns itself; the voice process owns that"
    )
    assert "authorize" not in source, "the overlay is authorizing its own actions"


# -- the overlay as an approval channel ----------------------------------


def test_the_approve_button_is_inert_briefly_after_it_appears():
    """A click is as cheap as saying "yes".

    The overlay appears over whatever you were working in, and it can appear
    *under your cursor* mid-click — so an approval could be granted by a click
    aimed at something else. Voice answers this with a token you cannot say by
    accident; the pointer equivalent is time.
    """
    source = code_only(APP_JS.read_text())
    assert "ARM_DELAY_MS" in source
    assert "Date.now() < approveArmedAt" in source, (
        "the arm delay is decorative — nothing checks it on click"
    )


def test_the_arm_delay_cannot_be_used_to_block_an_approval():
    """A rejected early click must not restart the timer, or a stuck mouse
    button becomes a denial of service on every approval."""
    source = code_only(APP_JS.read_text())
    match = re.search(r'yes\.addEventListener\("click".*?\n    \}\);', source, re.S)
    assert match, "approve click handler not found"
    assert "approveArmedAt =" not in match.group(0), (
        "the click handler reschedules the arm delay"
    )


def test_the_approval_card_shows_the_concrete_arguments():
    """Same requirement as the voice gate speaking them. A dialog that says
    "send an email?" without the recipient is a rubber stamp."""
    source = code_only(APP_JS.read_text())
    match = re.search(r"approval_pending\(event\)\s*\{(.*?)\n  \},", source, re.S)
    assert match, "approval_pending handler not found"
    body = match.group(1)
    assert "renderArgs" in body, "the dialog does not render the arguments"
    assert "prompt.tool" in body
    assert "prompt.taint" in body, "the taint warning is not shown"


def test_the_dialog_renders_only_broker_supplied_fields():
    """Every field drawn must come off `event.prompt`.

    If the handler read anything else — a sibling key, a cached string, a
    value the model supplied through another event — the dialog could say one
    thing while the action does another.
    """
    source = code_only(APP_JS.read_text())
    match = re.search(r"approval_pending\(event\)\s*\{(.*?)\n  \},", source, re.S)
    body = match.group(1)

    read = set(re.findall(r"\bprompt\.(\w+)", body)) | set(
        re.findall(r"\bevent\.(\w+)", body)
    )
    allowed = {"tool", "args", "args_digest", "reason", "taint", "tier",
               "origin", "turn_id", "prompt"}
    assert read <= allowed, f"the dialog reads fields outside the prompt: {read - allowed}"


def test_an_overlay_approval_resolution_clears_the_card():
    """The other channel answering must take the question off the screen."""
    source = code_only(APP_JS.read_text())
    match = re.search(r"approval_resolved\(event\)\s*\{(.*?)\n  \},", source, re.S)
    assert match, "approval_resolved handler not found"
    assert "pendingApproval = null" in match.group(1)


# -- icons ------------------------------------------------------------------


def test_every_tauri_icon_is_rgba():
    """Tauri's codegen rejects truecolour PNGs outright — `icon ... is not
    RGBA` — and it fails at macro expansion, so the error arrives as "proc
    macro panicked" with the real reason buried in a help line.

    A regenerated icon set shipped as colour type 2 and broke `cargo check`
    on *both* platforms. The CI result named only Windows, because the macOS
    job was still queued, which sent the first diagnosis in the wrong
    direction entirely.
    """
    import struct

    icons = OVERLAY / "src-tauri" / "icons"
    pngs = sorted(icons.glob("*.png"))
    assert pngs, "no icons found"
    for path in pngs:
        header = path.read_bytes()
        assert header[:8] == b"\x89PNG\r\n\x1a\n", f"{path.name} is not a PNG"
        width, height, depth, colour = struct.unpack(">IIBB", header[16:26])
        assert colour == 6, (
            f"{path.name} has PNG colour type {colour}; Tauri requires 6 "
            f"(truecolour with alpha)")
        assert depth == 8 and width == height


def test_the_ico_uses_dib_entries_at_small_sizes():
    """Windows resource embedding — what `tauri-build` does to stamp the icon
    into the .exe — expects uncompressed BITMAPINFOHEADER entries at the
    small sizes. PNG-in-ICO is legal per spec and is what macOS tooling
    emits; it is the kind of thing that previews fine and fails in a linker.

    Not yet confirmed as the cause of the Windows cargo failure — the logs
    for that need admin rights this checkout does not have. It is the more
    compatible format either way.
    """
    import struct

    data = (OVERLAY / "src-tauri" / "icons" / "icon.ico").read_bytes()
    _, kind, count = struct.unpack("<HHH", data[:6])
    assert kind == 1 and count >= 4

    for index in range(count):
        head = 6 + 16 * index
        width, _h, _c, _r, _p, bpp, size, offset = struct.unpack(
            "<BBBBHHII", data[head:head + 16])
        pixels = width or 256
        is_png = data[offset:offset + 8] == b"\x89PNG\r\n\x1a\x08"[:8] or \
            data[offset:offset + 4] == b"\x89PNG"
        assert bpp == 32, f"{pixels}px entry is not 32-bit"
        if pixels <= 64:
            assert not is_png, (
                f"the {pixels}px entry is PNG-compressed; Windows resource "
                f"tooling expects an uncompressed DIB below 128px")


def test_the_windows_and_macos_icon_bundles_exist():
    """`tauri.conf.json` lists both, and a missing one fails the release
    build rather than the check build — much later, and only on a tag."""
    icons = OVERLAY / "src-tauri" / "icons"
    assert (icons / "icon.ico").exists(), "Windows NSIS/MSI needs an .ico"
    assert (icons / "icon.icns").exists(), "macOS .dmg needs an .icns"

    config = json.loads(CONFIG.read_text())
    listed = set(config["bundle"]["icon"])
    for required in ("icons/icon.ico", "icons/icon.icns"):
        assert required in listed, f"{required} is not in bundle.icon"
    for entry in listed:
        assert (OVERLAY / "src-tauri" / entry).exists(), f"{entry} is missing"


def test_the_bundle_targets_cover_both_platforms():
    config = json.loads(CONFIG.read_text())
    targets = set(config["bundle"]["targets"])
    assert {"dmg"} <= targets, "no macOS installer target"
    assert {"nsis", "msi"} <= targets, "no Windows installer targets"
