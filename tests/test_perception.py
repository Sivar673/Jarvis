"""Perception and synthetic input.

Three things are being asserted here, and only the third is about the tools
themselves:

  1. **Looking costs the turn its standing authority.** A turn that has read
     the screen is tainted, so it cannot spend a standing grant on a
     confirm-tier action in any autonomy mode. The tests reach this through
     the broker rather than through `autonomy.py`, because the claim is a
     property of the trust boundary and not of the wiring — if somebody
     rewrote autonomy tomorrow, these should still pass.

  2. **A click is checked against the screen immediately before it lands.**
     Coordinates are literal, so nothing resolves late — but literal is not
     still-true, and the window between approval and event is a TOCTOU gap of
     the same shape safeio closes for paths.

  3. **The payload of a keystroke does not reach the log.**

The adapter is substituted throughout. A test suite that drives the real
mouse is a test suite that cannot run while anybody is using the machine, and
one that asserts on the real screen asserts on whatever happens to be open.
The handful of tests that do touch the machine are at the bottom, skipped
unless macOS has actually granted Accessibility.
"""

from __future__ import annotations

import json
import sys

import pytest

from jarvis.autonomy import NEVER_AUTOMATIC, Mode, Scope
from jarvis.autonomy import apply as apply_mode
from jarvis.broker import Broker
from jarvis.config import PolicyConfig, ToolRule
from jarvis.device import host
from jarvis.osadapter.base import DisplayInfo, OSAdapter, UIElement
from jarvis.provenance import Channel, TurnContext
from jarvis.servers import control, perceive
from jarvis.tiers import Origin, Tier

RETINA = DisplayInfo(index=0, pixel_width=3024, pixel_height=1964,
                     point_width=1512, point_height=982, main=True)


class FakeDesktop(OSAdapter):
    """A machine whose screen is whatever the test says it is."""

    name = "fake"

    def __init__(self, *, at=None, focused=None, permitted=True, tree=None):
        self.at = at
        self.focused = focused
        self.permitted = permitted
        self.tree = tree if tree is not None else []
        self.events: list[tuple] = []

    def input_permitted(self):
        return (True, "") if self.permitted else (False, "Accessibility is off")

    def displays(self):
        return [RETINA]

    def capture_screen(self, destination, *, display=None, region=None):
        with open(destination, "wb") as handle:
            handle.write(b"\x89PNG\r\n\x1a\n" + b"0" * 64)
        if region is not None:
            x, y, w, h = region
            return DisplayInfo(index=0, pixel_width=w * 2, pixel_height=h * 2,
                               point_width=w, point_height=h, main=True)
        return RETINA

    def ui_tree(self, app=None, *, depth=6, limit=400):
        return self.tree[:limit]

    def element_at(self, x, y):
        return self.at

    def focused_element(self):
        return self.focused

    def click(self, x, y, *, button="left", count=1):
        self.events.append(("click", x, y, button, count))
        return "clicked"

    def drag(self, x1, y1, x2, y2):
        self.events.append(("drag", x1, y1, x2, y2))
        return "dragged"

    def scroll(self, x, y, *, dx=0, dy=0):
        self.events.append(("scroll", x, y, dx, dy))
        return "scrolled"

    def type_text(self, text):
        self.events.append(("type", text))
        return "typed"

    def hotkey(self, combination):
        self.events.append(("hotkey", combination))
        return "pressed"


BUTTON = UIElement(ref="e7", role="AXButton", title="Submit",
                   bounds=(400, 290, 80, 24), app="Mail")


@pytest.fixture
def env(tmp_path):
    root = (tmp_path / "work").resolve()
    root.mkdir(parents=True)
    config = PolicyConfig(
        roots=[root],
        tool_rules=[
            ToolRule(tool="screen.capture", tier=Tier.AUTO),
            ToolRule(tool="screen.displays", tier=Tier.AUTO),
            ToolRule(tool="gui.inspect_tree", tier=Tier.AUTO),
            ToolRule(tool="gui.focused", tier=Tier.AUTO),
            ToolRule(tool="gui.scroll", tier=Tier.AUTO),
            # Auto here so the tool *bodies* get exercised. These ship at
            # confirm tier, which is asserted separately against the real
            # policy.toml — mixing the two would mean every test of the
            # verification logic was really a test of the approval gate, and
            # the gate would be the only thing proved.
            ToolRule(tool="gui.click", tier=Tier.AUTO),
            ToolRule(tool="gui.double_click", tier=Tier.AUTO),
            ToolRule(tool="gui.right_click", tier=Tier.AUTO),
            ToolRule(tool="gui.drag", tier=Tier.AUTO),
            ToolRule(tool="gui.type_text", tier=Tier.AUTO),
            ToolRule(tool="gui.hotkey", tier=Tier.AUTO),
            ToolRule(tool="fs.write", tier=Tier.CONFIRM),
        ],
        default_tier=Tier.NEVER,
        audit_path=tmp_path / "audit.jsonl",
        killswitch_path=tmp_path / "HALTED",
        queue_path=tmp_path / "queue.jsonl",
        memory_path=root / "memory.jsonl",
    )
    return {"root": root, "tmp": tmp_path, "config": config,
            "broker": Broker(config)}


def servers(env, desktop, monkeypatch):
    monkeypatch.setattr(perceive, "current", lambda: desktop)
    monkeypatch.setattr(control, "current", lambda: desktop)
    return (perceive.build(env["broker"]), control.build(env["broker"]))


def run(server, tool, turn=None, *, origin=Origin.USER_DIRECTED, **args):
    turn = turn if turn is not None else TurnContext(user_present=True, device=host())
    return server.dispatch(tool, args, turn, origin=origin)


INPUT_VERBS = ["gui.click", "gui.double_click", "gui.right_click",
               "gui.drag", "gui.type_text", "gui.hotkey"]


# ---------------------------------------------------------------------------
# 1. Looking at the screen costs the turn its standing authority.
# ---------------------------------------------------------------------------


def test_reading_the_screen_taints_the_turn_on_its_own_channel(env, monkeypatch):
    eyes, _ = servers(env, FakeDesktop(tree=[BUTTON]), monkeypatch)
    turn = TurnContext(user_present=True, device=host())

    assert not turn.is_tainted
    run(eyes, "gui.inspect_tree", turn)

    assert turn.is_tainted
    assert [s.channel for s in turn.taint] == [Channel.SCREEN]


def test_capturing_the_screen_taints_even_though_no_model_reads_the_pixels(
        env, monkeypatch):
    """The taint attaches when the screen is read, not when it is interpreted.

    There is no vision provider in this build, so the PNG reaches nobody — but
    pinning the boundary to "a capture happened" rather than "a model looked"
    means the day one is added, nothing here needs revisiting.
    """
    eyes, _ = servers(env, FakeDesktop(), monkeypatch)
    turn = TurnContext(user_present=True, device=host())

    result = run(eyes, "screen.capture", turn)

    assert result.ok, result.text
    assert [s.channel for s in turn.taint] == [Channel.SCREEN]


def test_a_turn_that_looked_at_the_screen_cannot_spend_a_standing_grant(
        env, monkeypatch):
    """The property the whole channel exists for.

    Asserted against the broker, not against `autonomy.apply`. Nothing in
    perceive.py implements it: `requires_fresh_approval` reaches this
    conclusion from the channel alone.
    """
    from jarvis.errors import ApprovalRequired

    broker = env["broker"]
    eyes, _ = servers(env, FakeDesktop(tree=[BUTTON]), monkeypatch)
    turn = TurnContext(user_present=True, device=host())
    broker.standing.attach(turn)
    apply_mode(Mode.AUTONOMOUS, broker, turn, ["fs.write"],
               scope=Scope(path_prefix=env["root"]))

    # Clean turn: the standing grant covers it.
    target = env["root"] / "note.txt"
    from jarvis.broker import ToolRequest
    granted = broker.authorize(
        ToolRequest(tool="fs.write", args={"path": str(target)},
                    origin=Origin.USER_DIRECTED, path_args=("path",), writes=True),
        turn)
    assert granted.via == "standing_grant"

    # Same turn, after looking at the screen.
    run(eyes, "gui.inspect_tree", turn)
    with pytest.raises(ApprovalRequired):
        broker.authorize(
            ToolRequest(tool="fs.write", args={"path": str(target)},
                        origin=Origin.USER_DIRECTED, path_args=("path",),
                        writes=True),
            turn)


def test_the_approval_prompt_names_the_screen_rather_than_a_generic_tool(
        env, monkeypatch):
    """"Something on your screen asked for this" is a different warning from
    "a file you read asked for this", and the user should get the accurate
    one.

    Asserted on `prompt.render()`, which is the text the user reads. The
    exception's own message says only "turn processed untrusted content" — it
    is a control-flow signal, and the channel lives on the prompt.
    """
    from jarvis.errors import ApprovalRequired
    from jarvis.broker import ToolRequest

    broker = env["broker"]
    eyes, _ = servers(env, FakeDesktop(tree=[BUTTON]), monkeypatch)
    turn = TurnContext(user_present=True, device=host())
    run(eyes, "gui.inspect_tree", turn)

    with pytest.raises(ApprovalRequired) as raised:
        broker.authorize(
            ToolRequest(tool="fs.write",
                        args={"path": str(env["root"] / "x.txt")},
                        origin=Origin.USER_DIRECTED, path_args=("path",),
                        writes=True),
            turn)

    shown = raised.value.prompt.render()
    assert "screen:" in shown
    assert "gui.inspect_tree" in shown
    assert "did not author" in shown


def test_the_shipped_policy_puts_every_input_verb_at_confirm(tmp_path):
    """Asserted against policy.toml itself, not against a fixture.

    The fixtures below run these at auto so the bodies execute; without this
    test, loosening the real policy would break nothing.
    """
    from jarvis.config import load

    shipped = load()
    for verb in INPUT_VERBS:
        assert shipped.tier_for_tool(verb, {})[0] is Tier.CONFIRM, verb
    for read in ("screen.capture", "gui.inspect_tree", "gui.focused",
                 "gui.scroll"):
        assert shipped.tier_for_tool(read, {})[0] is Tier.AUTO, read


def test_no_autonomy_mode_grants_synthetic_input(tmp_path):
    """Every clicking and typing verb is withheld in every mode, including
    AUTONOMOUS — they bypass every path check the broker performs.

    Built on the shipped policy because `autonomy.apply` only considers
    confirm-tier tools; run against a fixture that had relaxed them to auto,
    this would pass for the wrong reason.
    """
    from jarvis.config import load

    shipped = load()
    broker = Broker(shipped)

    for mode in Mode:
        turn = TurnContext(user_present=True, device=host())
        broker.standing.attach(turn)
        state = apply_mode(mode, broker, turn, INPUT_VERBS)
        assert not state.granted, f"{mode.label} granted {state.granted}"
        assert set(state.withheld) == set(INPUT_VERBS)


def test_scroll_is_the_only_input_verb_that_is_not_withheld():
    """It cannot activate a control, and an agent that must ask to read
    further down a page is one nobody leaves switched on.

    Both halves are asserted. Checking only that scroll is absent left the
    test green when every other verb was removed from the list too — found by
    mutating NEVER_AUTOMATIC back to just `shell.run`, which this file's
    other test caught and this one did not.
    """
    assert set(INPUT_VERBS) <= NEVER_AUTOMATIC
    assert "gui.scroll" not in NEVER_AUTOMATIC
    assert "shell.run" in NEVER_AUTOMATIC


# ---------------------------------------------------------------------------
# 2. A click is re-checked against the screen immediately before it lands.
# ---------------------------------------------------------------------------


def test_a_click_refuses_when_the_interface_moved_under_it(env, monkeypatch):
    """The test that fails against a click with no verification.

    The user approved clicking Submit at 440,300. By the time the event would
    be posted a sheet has dropped and that point holds Delete. The
    coordinates never changed, so no argument resolved late — and the click
    is still wrong.
    """
    moved = UIElement(ref="e3", role="AXButton", title="Delete Account",
                      bounds=(400, 290, 80, 24))
    desktop = FakeDesktop(at=moved)
    _, hands = servers(env, desktop, monkeypatch)

    result = run(hands, "gui.click", x=440, y=300, expect="Submit")

    assert "refused" in result.text
    assert "Delete Account" in result.text and "Submit" in result.text
    assert desktop.events == [], "a refused click must post no event"


def test_the_refusal_quotes_the_descriptor_the_check_actually_compared(
        env, monkeypatch):
    """Both sides read `UIElement.descriptor()`.

    A refusal that quoted a differently-built string than the comparison used
    would send the caller looking for text that is not what failed.
    """
    found = UIElement(ref="e1", role="AXMenuItem", title="Move to Trash",
                      value="archive", bounds=(10, 10, 40, 10))
    _, hands = servers(env, FakeDesktop(at=found), monkeypatch)

    result = run(hands, "gui.click", x=20, y=15, expect="Submit")

    assert found.descriptor() in result.text


def test_a_click_with_neither_expect_nor_blind_is_refused(env, monkeypatch):
    """Omitting a field must not be a route to the unchecked behaviour."""
    desktop = FakeDesktop(at=BUTTON)
    _, hands = servers(env, desktop, monkeypatch)

    result = run(hands, "gui.click", x=440, y=300)

    assert "refused" in result.text
    assert "blind=true" in result.text
    assert desktop.events == []


def test_blind_is_an_explicit_argument_and_it_works(env, monkeypatch):
    """A canvas or a Chromium surface publishes no element. Clicking it is
    allowed — by saying so, in an argument the prompt and the log both show."""
    desktop = FakeDesktop(at=None)
    _, hands = servers(env, desktop, monkeypatch)

    result = run(hands, "gui.click", x=440, y=300, blind=True)

    assert result.ok and "without verifying" in result.text
    assert desktop.events == [("click", 440, 300, "left", 1)]


def test_expecting_something_where_nothing_is_published_refuses(env, monkeypatch):
    desktop = FakeDesktop(at=None)
    _, hands = servers(env, desktop, monkeypatch)

    result = run(hands, "gui.click", x=440, y=300, expect="Submit")

    assert "refused" in result.text and "blind=true" in result.text
    assert desktop.events == []


def test_a_disabled_element_refuses_rather_than_reporting_a_successful_click(
        env, monkeypatch):
    """Clicking a greyed-out button does nothing and would otherwise be
    reported as having worked, which is the worst of both."""
    greyed = UIElement(ref="e9", role="AXButton", title="Submit",
                       bounds=(400, 290, 80, 24), enabled=False)
    desktop = FakeDesktop(at=greyed)
    _, hands = servers(env, desktop, monkeypatch)

    result = run(hands, "gui.click", x=440, y=300, expect="Submit")

    assert "refused" in result.text and "disabled" in result.text
    assert desktop.events == []


def test_the_check_tolerates_a_title_that_grew_a_count_or_an_ellipsis(
        env, monkeypatch):
    """Lenient on purpose: exact matching fails on every real interface,
    where a button is "Save…" or a tab is "Inbox (3)"."""
    real = UIElement(ref="e2", role="AXButton", title="Save…",
                     bounds=(400, 290, 80, 24))
    desktop = FakeDesktop(at=real)
    _, hands = servers(env, desktop, monkeypatch)

    result = run(hands, "gui.click", x=440, y=300, expect="Save")

    assert result.ok and desktop.events == [("click", 440, 300, "left", 1)]


def test_every_pointer_verb_goes_through_the_same_check(env, monkeypatch):
    """double_click, right_click and drag are separate tools so they can hold
    separate policy, not so they can hold separate safety."""
    moved = UIElement(ref="e3", role="AXButton", title="Delete",
                      bounds=(400, 290, 80, 24))
    for tool, extra in (("gui.double_click", {}),
                        ("gui.right_click", {}),
                        ("gui.drag", {"to_x": 500, "to_y": 400})):
        desktop = FakeDesktop(at=moved)
        _, hands = servers(env, desktop, monkeypatch)
        result = run(hands, tool, x=440, y=300, expect="Submit", **extra)
        assert "refused" in result.text, tool
        assert desktop.events == [], tool


def test_typing_checks_what_has_focus_not_what_was_last_clicked(env, monkeypatch):
    field = UIElement(ref="f1", role="AXTextField", title="To",
                      bounds=(0, 0, 100, 20))
    desktop = FakeDesktop(focused=field)
    _, hands = servers(env, desktop, monkeypatch)

    wrong = run(hands, "gui.type_text", text="hello", expect="Search")
    assert "refused" in wrong.text and "To" in wrong.text
    assert desktop.events == []

    right = run(hands, "gui.type_text", text="hello", expect="To")
    assert right.ok and desktop.events == [("type", "hello")]


# ---------------------------------------------------------------------------
# The pixel/point guard.
# ---------------------------------------------------------------------------


def test_pixel_coordinates_are_refused_and_the_scale_is_named(env, monkeypatch):
    """The expensive mistake, caught by arithmetic.

    A capture of this display is 3024x1964 while every coordinate here is in
    the 1512x982 point space. A vision model reporting what it saw in the
    image produces numbers roughly twice too large — which land outside every
    display, so the guard catches them before anything is clicked.
    """
    desktop = FakeDesktop(at=BUTTON)
    _, hands = servers(env, desktop, monkeypatch)

    result = run(hands, "gui.click", x=2800, y=1600, expect="Submit")

    assert "refused" in result.text
    assert "divide by 2" in result.text
    assert desktop.events == []


def test_a_point_outside_every_display_is_refused(env, monkeypatch):
    desktop = FakeDesktop(at=BUTTON)
    _, hands = servers(env, desktop, monkeypatch)

    result = run(hands, "gui.click", x=99999, y=99999, expect="Submit")

    assert "refused" in result.text and "not on any display" in result.text
    assert desktop.events == []


def test_the_drag_landing_point_is_checked_too(env, monkeypatch):
    desktop = FakeDesktop(at=BUTTON)
    _, hands = servers(env, desktop, monkeypatch)

    result = run(hands, "gui.drag", x=440, y=300, to_x=99999, to_y=10,
                 expect="Submit")

    assert "refused" in result.text
    assert desktop.events == []


# ---------------------------------------------------------------------------
# 3. The payload of a keystroke does not reach the log.
# ---------------------------------------------------------------------------


def _audit_lines(env):
    path = env["config"].audit_path
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line]


def test_typed_text_is_masked_in_the_audit_log(env, monkeypatch):
    """~/Jarvis/audit.jsonl must not become a transcript of every keystroke.

    Synthetic typing is the one argument that is by definition whatever is
    about to be entered into a field, and Jarvis cannot tell a search box from
    a password prompt.
    """
    secret = "hunter2-correct-horse-battery-staple"
    field = UIElement(ref="f1", role="AXTextField", title="Password",
                      bounds=(0, 0, 100, 20))
    _, hands = servers(env, FakeDesktop(focused=field), monkeypatch)

    run(hands, "gui.type_text", text=secret, expect="Password")

    raw = env["config"].audit_path.read_text()
    assert secret not in raw
    assert f"{len(secret)} chars" in raw


def test_the_mask_still_identifies_the_text_to_anyone_holding_it(env, monkeypatch):
    """Masking is not deletion. "What did it type?" stays answerable against a
    candidate string — you can prove the log matches a value you already
    have, without the log holding it for you."""
    import hashlib

    secret = "a-very-specific-string"
    field = UIElement(ref="f1", role="AXTextField", title="Search",
                      bounds=(0, 0, 100, 20))
    _, hands = servers(env, FakeDesktop(focused=field), monkeypatch)

    run(hands, "gui.type_text", text=secret, expect="Search")

    expected = hashlib.sha256(secret.encode()).hexdigest()[:16]
    assert expected in env["config"].audit_path.read_text()
    assert hashlib.sha256(b"something else").hexdigest()[:16] not in \
        env["config"].audit_path.read_text()


def test_an_absent_argument_and_a_masked_one_do_not_look_alike(env, monkeypatch):
    """A deleted key would read as "the tool was called without it", which is
    a different and misleading fact."""
    from jarvis.broker import _mask

    assert _mask({"text": "abc"}, ("text",))["text"].startswith("<3 chars")
    assert "text" not in _mask({}, ("text",))
    assert _mask({"text": "abc"}, ())["text"] == "abc"


def test_the_reply_does_not_echo_the_text_back_into_the_transcript(
        env, monkeypatch):
    """The log is not the only copy. A result line quoting the payload would
    put it in the conversation history too."""
    secret = "another-secret-value"
    field = UIElement(ref="f1", role="AXTextField", title="Search",
                      bounds=(0, 0, 100, 20))
    _, hands = servers(env, FakeDesktop(focused=field), monkeypatch)

    result = run(hands, "gui.type_text", text=secret, expect="Search")

    assert result.ok
    assert secret not in result.text
    assert str(len(secret)) in result.text


def test_only_type_text_declares_a_redacted_argument(env, monkeypatch):
    """A blanket rule on arguments called `text` would gut the log: both
    clipboard.write and fs.write carry content worth keeping."""
    _, hands = servers(env, FakeDesktop(), monkeypatch)
    declared = {name: spec.redact_args for name, spec in hands._tools.items()}

    assert declared["gui.type_text"] == ("text",)
    assert all(not redacted for name, redacted in declared.items()
               if name != "gui.type_text")


# ---------------------------------------------------------------------------
# Refusals that are not about safety but about being legible.
# ---------------------------------------------------------------------------


def test_every_tool_refuses_clearly_when_accessibility_is_not_granted(
        env, monkeypatch):
    """macOS answers an untrusted process with an empty tree and silently
    dropped input — neither fails loudly, so it is asked up front rather than
    reported as "no elements found" for a screen full of buttons."""
    desktop = FakeDesktop(permitted=False, at=BUTTON, tree=[BUTTON])
    eyes, hands = servers(env, desktop, monkeypatch)

    for server, tool, args in (
            (eyes, "gui.inspect_tree", {}),
            (eyes, "gui.focused", {}),
            (hands, "gui.click", {"x": 440, "y": 300, "blind": True}),
            (hands, "gui.scroll", {"x": 440, "y": 300, "dy": -3}),
            (hands, "gui.type_text", {"text": "x", "blind": True}),
            (hands, "gui.hotkey", {"combination": "cmd+s"}),
    ):
        result = run(server, tool, **args)
        assert "refused" in result.text, tool
        assert "Accessibility" in result.text, tool
    assert desktop.events == []


def test_an_unknown_modifier_is_refused_rather_than_dropped():
    """"cmd+shift+delete" quietly becoming "cmd+delete" is a different and
    possibly destructive keystroke, reported as a success."""
    if sys.platform != "darwin":
        pytest.skip("the keycode table is the macOS one")
    from jarvis.osadapter.macos import _parse_combination
    from jarvis.osadapter.base import Unsupported

    assert _parse_combination("cmd+shift+4") == (("command", "shift"), "4")
    assert _parse_combination("Escape") == ((), "escape")
    with pytest.raises(Unsupported):
        _parse_combination("hyper+a")
    with pytest.raises(Unsupported):
        _parse_combination("cmd+nosuchkey")


def test_an_empty_scroll_is_refused_rather_than_posted(env, monkeypatch):
    desktop = FakeDesktop(), 
    desktop = FakeDesktop()
    _, hands = servers(env, desktop, monkeypatch)

    assert "refused" in run(hands, "gui.scroll", x=10, y=10).text
    assert desktop.events == []


def test_typing_more_than_the_limit_is_refused(env, monkeypatch):
    """Typing is one event per character and cannot be interrupted."""
    desktop = FakeDesktop(focused=UIElement(ref="f", role="AXTextField",
                                           title="Body", bounds=(0, 0, 9, 9)))
    _, hands = servers(env, desktop, monkeypatch)

    result = run(hands, "gui.type_text", text="x" * 5000, expect="Body")

    assert "refused" in result.text and desktop.events == []


def test_an_unsupported_platform_says_which_one(env, monkeypatch):
    monkeypatch.setattr(perceive, "current", lambda: OSAdapter())
    monkeypatch.setattr(control, "current", lambda: OSAdapter())
    eyes = perceive.build(env["broker"])

    result = run(eyes, "screen.displays")

    assert not result.ok
    assert "not supported" in result.text


# ---------------------------------------------------------------------------
# Captures are files Jarvis names, in a place Jarvis chooses.
# ---------------------------------------------------------------------------


def test_a_capture_reports_both_coordinate_spaces_every_time(env, monkeypatch):
    """Said on every capture, because the 2x mistake is invisible until a
    click lands in the wrong place."""
    eyes, _ = servers(env, FakeDesktop(), monkeypatch)

    result = run(eyes, "screen.capture")

    assert "3024x1964 pixels" in result.text
    assert "1512x982 points" in result.text
    assert "points, not pixels" in result.text


def test_the_model_does_not_choose_where_a_capture_is_written(env, monkeypatch):
    """A screenshot's filename carries nothing the model needs to decide, and
    making it an argument would turn every capture into an arbitrary PNG write
    inside the roots."""
    eyes, _ = servers(env, FakeDesktop(), monkeypatch)
    spec = eyes._tools["screen.capture"]

    assert spec.path_args == ()
    assert "path" not in spec.schema.get("properties", {})

    run(eyes, "screen.capture")
    written = list(perceive.capture_directory(env["broker"]).glob("*.png"))
    assert len(written) == 1
    assert written[0].parent.parent == env["config"].audit_path.parent


def test_captures_are_pruned_to_a_working_buffer(env, monkeypatch):
    """A folder of screenshots is a fuller record of a session than anything
    else Jarvis writes."""
    directory = perceive.capture_directory(env["broker"])
    directory.mkdir(parents=True)
    for index in range(60):
        (directory / f"2026{index:04d}.png").write_bytes(b"old")

    eyes, _ = servers(env, FakeDesktop(), monkeypatch)
    run(eyes, "screen.capture")

    remaining = sorted(directory.glob("*.png"))
    assert len(remaining) == perceive.KEEP_CAPTURES
    assert remaining[-1].read_bytes().startswith(b"\x89PNG")


def test_a_region_with_no_area_is_refused(env, monkeypatch):
    eyes, _ = servers(env, FakeDesktop(), monkeypatch)

    assert "refused" in run(eyes, "screen.capture", region=[0, 0, 100]).text


def test_an_empty_tree_explains_itself_rather_than_reporting_a_blank_screen(
        env, monkeypatch):
    """Chromium and Electron publish nothing inside their window frame, and a
    model told "no elements" would conclude the screen is blank."""
    eyes, _ = servers(env, FakeDesktop(tree=[]), monkeypatch)

    result = run(eyes, "gui.inspect_tree", app="Slack")

    assert "Slack" in result.text
    assert "browser.*" in result.text


# ---------------------------------------------------------------------------
# Against the real machine. Skipped unless macOS has granted Accessibility,
# because without it the AX tree reads empty and these would assert nothing.
# ---------------------------------------------------------------------------


def _accessible() -> bool:
    if sys.platform != "darwin":
        return False
    try:
        from jarvis.osadapter.macos import MacAdapter
        return MacAdapter().input_permitted()[0]
    except Exception:  # noqa: BLE001
        return False


real = pytest.mark.skipif(not _accessible(),
                          reason="needs macOS with Accessibility granted")


@real
def test_the_real_display_reports_a_consistent_scale():
    from jarvis.osadapter.macos import MacAdapter

    screens = MacAdapter().displays()
    assert screens
    for screen in screens:
        assert screen.pixel_width >= screen.point_width
        assert 1.0 <= screen.scale <= 3.0


@real
def test_a_real_capture_lands_in_the_point_space_it_claims(tmp_path):
    """The region argument is in points and the file comes out in pixels.

    Worth asserting against the real `screencapture` rather than trusting the
    man page: a 400x300 point region produces an 800x600 pixel file on a 2x
    display, and getting that backwards is the whole pixel/point bug.
    """
    from jarvis.osadapter.macos import MacAdapter

    adapter = MacAdapter()
    if adapter.displays()[0].scale == 1.0:
        pytest.skip("needs a scaled display to tell the two spaces apart")
    destination = tmp_path / "region.png"

    taken = adapter.capture_screen(str(destination), region=(0, 0, 400, 300))

    assert destination.exists()
    assert (taken.point_width, taken.point_height) == (400, 300)
    header = destination.read_bytes()[16:24]
    width = int.from_bytes(header[0:4], "big")
    height = int.from_bytes(header[4:8], "big")
    assert (width, height) == (800, 600)


@real
def test_the_real_accessibility_tree_hit_tests_to_something_on_screen():
    """`element_at` must agree with the tree about what is where."""
    from jarvis.osadapter.macos import MacAdapter

    adapter = MacAdapter()
    screen = adapter.displays()[0]
    middle = (screen.point_width // 2, screen.point_height // 2)

    found = adapter.element_at(*middle)
    if found is None:
        pytest.skip("nothing with an accessibility identity in the middle")
    assert found.role
    assert found.descriptor()
