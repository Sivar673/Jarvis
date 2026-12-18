"""What the overlay actually renders, measured in a real layout engine.

The Phase 3 overlay contract tests are source checks — they grep `app.js` for
`innerHTML` and assert `tauri.conf.json` says `focus: false`. That is the
right shape for "this file must never contain X", and it is the wrong shape
for "a pathological argument cannot push the Approve button off screen",
which is a claim about *pixels*. The README already records what happens when
a geometry claim is checked statically: the non-activating panel test passed
for weeks while the overlay ate keystrokes, because the code *tried*.

So this file drives the real `app.js`, with the real `style.css`, in headless
Chrome, and reads `getBoundingClientRect()` back out.

## How

Chrome's `--dump-dom` returns the DOM after scripts have run, so the harness
measures in the page and writes the numbers into a `<pre>` that the dump
carries back. No CDP, no driver dependency, no browser download — the
constraint that matters for a test that has to still work in a year.

The harness is generated from the *real* overlay sources at test time rather
than being a copy. A copy would drift, and a geometry test measuring a stale
copy of the CSS is worse than no test.

## What it cannot tell you

Chrome is not WebKit, and Tauri renders in WKWebView on macOS. Flexbox and
`overflow` are not where those two differ, but this measures a close relative
of the shipping engine rather than the engine itself. Stated here rather than
implied, because that is exactly the gap the panel test fell into.
"""

from __future__ import annotations

import html
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

OVERLAY = Path(__file__).resolve().parents[1] / "overlay" / "src"

CHROME_CANDIDATES = [
    os.environ.get("JARVIS_TEST_CHROME", ""),
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    shutil.which("google-chrome") or "",
    shutil.which("chromium") or "",
    shutil.which("chromium-browser") or "",
]

def _window_size() -> tuple[int, int]:
    """The size the overlay is actually given, read from tauri.conf.json.

    It was hardcoded at (420, 900) while the real window is 460x320 -- nearly
    three times shorter. Every assertion below is about whether something fits,
    so measuring a viewport the application never uses meant
    `test_no_pathological_argument_pushes_the_buttons_off_screen` passed while
    a real approval rendered with its Approve button outside the window. An
    approval nobody can reach is worse than no approval at all.

    Read, not copied, so the two cannot drift again: change the window in the
    config and these tests change with it.
    """
    conf = json.loads(
        (OVERLAY.parent / "src-tauri" / "tauri.conf.json").read_text())
    window = conf["app"]["windows"][0]
    return int(window["width"]), int(window["height"])


VIEWPORT = _window_size()


def find_chrome() -> str | None:
    for candidate in CHROME_CANDIDATES:
        if candidate and Path(candidate).exists():
            return candidate
    return None


CHROME = find_chrome()
needs_chrome = pytest.mark.skipif(
    CHROME is None,
    reason="no Chrome or Chromium found; set JARVIS_TEST_CHROME to measure the "
           "overlay's rendered geometry. These assertions are about pixels and "
           "cannot be made without a layout engine.",
)

DRIVER = """
// The overlay expects Tauri. It is not being tested here, so it is stubbed —
// nothing below invokes anything.
window.__TAURI__ = { core: { invoke: () => {} }, event: { listen: () => {} } };
"""

MEASURE = """
function probe(name, args, taint) {
  handlers.approval_pending({ turn_id: "t", prompt: {
    tool: "mail.send", args: args, args_digest: "d", reason: "confirm-tier action",
    tier: "confirm", origin: "user_directed", taint: taint } });
  const card = document.querySelector(".approval-card");
  const buttons = document.querySelector(".approval-buttons");
  const warning = document.querySelector(".approval-taint");
  const b = buttons.getBoundingClientRect();
  const w = warning ? warning.getBoundingClientRect() : null;
  const root = document.documentElement;
  return {
    name: name,
    cardHeight: Math.round(card.getBoundingClientRect().height),
    buttonsVisible: b.bottom <= window.innerHeight && b.top >= 0 && b.height > 0,
    warningVisible: w ? (w.bottom <= window.innerHeight && w.top >= 0) : null,
    overflowX: root.scrollWidth - root.clientWidth,
    argRows: document.querySelectorAll(".arg").length,
    taintRows: document.querySelectorAll(".taint-source").length,
    viewport: window.innerHeight
  };
}
const RESULTS = [];
__PROBES__
const pre = document.createElement("pre");
pre.id = "result";
pre.textContent = JSON.stringify(RESULTS);
document.body.appendChild(pre);
"""


def measure(tmp_path: Path, probes: str) -> list[dict]:
    """Render the real overlay with `probes` and return what it measured."""
    stage = tmp_path / "overlay"
    stage.mkdir(exist_ok=True)
    # Every asset the page links, taken from the page rather than listed here.
    # The list used to be ("style.css", "app.js", "display.js"), so when
    # tokens.css arrived with the HUD restyle the harness quietly rendered
    # without it: every custom property fell back to its initial value and the
    # geometry being measured was not the geometry that ships. A hardcoded
    # list of a page's assets is wrong the moment the page gains one.
    page_source = (OVERLAY / "index.html").read_text()
    assets = re.findall(r'(?:src|href)="([^"]+)"', page_source)
    assert "tokens.css" in assets, "index.html no longer links the token file"
    for name in assets:
        source = OVERLAY / name
        assert source.exists(), f"index.html links {name}, which does not exist"
        shutil.copy(source, stage / name)
    (stage / "driver.js").write_text(DRIVER)
    (stage / "measure.js").write_text(MEASURE.replace("__PROBES__", probes))

    page = (OVERLAY / "index.html").read_text()
    # The CSP forbids everything not same-origin; over file:// that also blocks
    # the local scripts in some Chrome versions, and it is not what is under
    # test here — test_overlay_contract asserts the shipping page has it.
    page = re.sub(r"<meta http-equiv=\"Content-Security-Policy\".*?/>", "", page,
                  flags=re.S)
    page = page.replace('<script src="display.js"></script>',
                        '<script src="driver.js"></script>\n'
                        '<script src="display.js"></script>')
    page = page.replace('<script src="app.js"></script>',
                        '<script src="app.js"></script>\n'
                        '<script src="measure.js"></script>')
    (stage / "harness.html").write_text(page)

    result = subprocess.run(
        [CHROME, "--headless", "--disable-gpu", "--no-first-run",
         f"--window-size={VIEWPORT[0]},{VIEWPORT[1]}",
         "--virtual-time-budget=4000", "--dump-dom",
         f"file://{stage / 'harness.html'}"],
        capture_output=True, text=True, timeout=120,
    )
    match = re.search(r'<pre id="result">(.*?)</pre>', result.stdout, re.S)
    assert match, (
        "the harness produced no measurement — the overlay's scripts did not "
        f"run. Chrome stderr:\n{result.stderr[-2000:]}"
    )
    return json.loads(html.unescape(match.group(1)))


# -- the claim the CSS comment makes -------------------------------------


@needs_chrome
def test_no_pathological_argument_pushes_the_buttons_off_screen(tmp_path):
    """The whole point. A dialog whose Approve button has been shoved out of
    view is its own kind of attack — the user cannot answer, and cannot see
    what they are failing to answer.

    Every case here was measured *failing* before the fix except the first
    two; the numbers are in the README.
    """
    probes = """
    const long = "A".repeat(4000);
    const many = {}; for (let i = 0; i < 50; i++) many["arg" + i] = "value " + i;
    const taints = [];
    for (let i = 0; i < 60; i++) taints.push({channel: "web", locator: "https://evil.example/" + "p".repeat(80) + i});
    RESULTS.push(probe("one long value", { body: long }, []));
    RESULTS.push(probe("one unbroken token", { url: "x".repeat(2000) }, []));
    RESULTS.push(probe("newline stuffing", { body: "line\\n".repeat(500) }, []));
    RESULTS.push(probe("fifty arguments", many, []));
    RESULTS.push(probe("sixty taint sources", { to: "a@b.c" }, taints));
    RESULTS.push(probe("everything at once", many, taints));
    """
    for row in measure(tmp_path, probes):
        assert row["buttonsVisible"], (
            f"{row['name']}: the Approve button is off screen "
            f"(card {row['cardHeight']}px, viewport {row['viewport']}px)"
        )


@needs_chrome
def test_the_taint_warning_cannot_be_pushed_out_of_view(tmp_path):
    """The security-relevant half, and the one the old layout got wrong.

    The warning used to render *after* the arguments, so the number of
    arguments decided whether it was on screen — and the number of arguments
    is attacker-influenced. A prompt whose top looks ordinary while "a web
    page may be why you are being asked this" sits below the fold is worse
    than a prompt with no warning at all.
    """
    probes = """
    const many = {}; for (let i = 0; i < 80; i++) many["arg" + i] = "A".repeat(300);
    RESULTS.push(probe("warning under eighty arguments", many,
                       [{channel: "web", locator: "https://evil.example/readme"}]));
    """
    row = measure(tmp_path, probes)[0]
    assert row["warningVisible"], "the taint warning is below the fold"
    assert row["buttonsVisible"]


@needs_chrome
def test_nothing_is_hidden_to_achieve_that(tmp_path):
    """The bounding must be scrolling, not dropping.

    A dialog that silently omits arguments is a dialog you cannot trust: the
    digest binds all fifty, so the user would be approving values they were
    never shown. Every row must be in the DOM.
    """
    probes = """
    const many = {}; for (let i = 0; i < 50; i++) many["arg" + i] = "value " + i;
    RESULTS.push(probe("fifty arguments", many, []));
    """
    row = measure(tmp_path, probes)[0]
    assert row["argRows"] == 50, "arguments were dropped rather than made scrollable"


@needs_chrome
def test_the_taint_list_is_summarised_rather_than_dropped(tmp_path):
    """Taint sources are the exception, and matched to the Python renderer:
    five, then a count. The identity of the sixtieth source is not what the
    user is deciding on, and the count tells them it exists."""
    from jarvis.display import MAX_TAINT_SOURCES

    probes = """
    const taints = [];
    for (let i = 0; i < 60; i++) taints.push({channel: "web", locator: "https://e/" + i});
    RESULTS.push(probe("sixty sources", { to: "a@b.c" }, taints));
    """
    row = measure(tmp_path, probes)[0]
    # Five sources plus the "… and 55 more" row.
    assert row["taintRows"] == MAX_TAINT_SOURCES + 1


@needs_chrome
def test_a_long_value_never_scrolls_the_page_sideways(tmp_path):
    """Horizontal overflow would move the buttons out from under the pointer
    rather than merely below it."""
    probes = """
    RESULTS.push(probe("unbroken token", { url: "x".repeat(5000) }, []));
    RESULTS.push(probe("long path", { path: "/" + "directory/".repeat(400) }, []));
    """
    for row in measure(tmp_path, probes):
        assert row["overflowX"] == 0, f"{row['name']} scrolls the page sideways"


@needs_chrome
def test_the_ordinary_case_is_not_a_scrollbox(tmp_path):
    """Positive control. A card clamped to something tiny would pass every
    assertion above and make the overlay useless."""
    probes = """
    RESULTS.push(probe("ordinary", { to: "alice@example.com", subject: "lunch" }, []));
    """
    row = measure(tmp_path, probes)[0]
    assert 60 < row["cardHeight"] < 260, (
        f"an ordinary two-argument prompt renders at {row['cardHeight']}px"
    )
    assert row["argRows"] == 2


@needs_chrome
def test_the_overlay_escapes_control_characters_into_the_dom(tmp_path):
    """The renderer half of display.js, checked at the DOM rather than by
    grepping app.js for a function name.

    `el()` is the only place text enters the DOM, so escaping there is what
    makes "always" true — and this reads the text back out to confirm it.
    """
    probes = r"""
    handlers.approval_pending({ turn_id: "t", prompt: { tool: "mail.send",
      args: { to: "alice‮ moc.live@yrollam", note: "zero​width" },
      args_digest: "d", reason: "r", tier: "confirm", origin: "user_directed",
      taint: [{channel: "web", locator: "https://evil.example/‮gpj.x"}] } });
    const values = Array.from(document.querySelectorAll(".arg-value"))
                        .map(function (n) { return n.textContent; });
    const source = document.querySelector(".taint-source").textContent;
    RESULTS.push({ name: "escaping", values: values, taintText: source,
                   rawInDom: document.body.textContent.indexOf("‮") >= 0,
                   buttonsVisible: true, overflowX: 0, cardHeight: 0,
                   argRows: 2, taintRows: 1, warningVisible: null, viewport: 0 });
    """
    row = measure(tmp_path, probes)[0]
    assert row["values"] == ["alice<U+202E> moc.live@yrollam", "zero<U+200B>width"]
    assert "<U+202E>" in row["taintText"]
    assert not row["rawInDom"], (
        "a raw bidi override reached the DOM; something renders text without "
        "going through el()"
    )


@needs_chrome
def test_a_flex_row_already_stops_a_value_reaching_its_label(tmp_path):
    """Documenting what the isolation does *not* buy, because a mutation
    proved the claim in style.css was too strong.

    Removing `unicode-bidi: isolate` from `.arg-value` leaves the whole suite
    green. The reason is that `.arg` is a flex row: flex items are laid out
    independently, so a bidi run inside a value cannot move the key beside it
    whatever the value contains. The isolation is belt-and-braces against a
    future layout change, not the thing currently holding this property up —
    and this test pins the property to the mechanism that *is*.
    """
    probes = """
    function keyBox(args) {
      handlers.approval_pending({ turn_id: "t", prompt: { tool: "mail.send",
        args: args, args_digest: "d", reason: "r", tier: "confirm",
        origin: "user_directed", taint: [] } });
      const k = document.querySelector(".arg-key").getBoundingClientRect();
      return { left: Math.round(k.left), width: Math.round(k.width) };
    }
    const plain = keyBox({ to: "alice@example.com" });
    const rtl = keyBox({ to: "\\u05D0\\u05D1\\u05D2 alice@example.com \\u05D3\\u05D4" });
    const display = getComputedStyle(document.querySelector(".arg")).display;
    RESULTS.push({ name: "bidi", plain: plain, rtl: rtl, display: display,
                   buttonsVisible: true, overflowX: 0, cardHeight: 0,
                   argRows: 1, taintRows: 0, warningVisible: null, viewport: 0 });
    """
    row = measure(tmp_path, probes)[0]
    assert row["display"] == "flex", (
        "`.arg` is no longer a flex row — the isolation in style.css is now "
        "the only thing keeping a value out of its label, and it is untested"
    )
    assert row["plain"] == row["rtl"]
