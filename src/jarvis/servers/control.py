"""Driving the machine: clicks, drags, scrolls and keystrokes.

## Read this part first

**Synthetic input bypasses every path check Jarvis has.** Not through a bug —
structurally. `fs.delete` resolves its argument, checks containment against
the declared roots, refuses the credential patterns and writes an audit line
naming the file. `gui.hotkey("cmd+delete")` moves whatever Finder has
selected to the Trash, and Jarvis does not know, and cannot know, what that
was. The same is true of `cmd+q` against unsaved work, of a click on "Send"
in a mail client, and of typing into a form that posts somewhere.

A keyboard and a mouse are, by construction, the union of every capability on
the machine. There is no policy expressible at this layer that narrows them,
because the layer has no idea what it is clicking on.

So the controls are these, and they are deliberately blunt:

**1. Every verb here is confirm-tier, and none of them is ever automatic.**
`autonomy.NEVER_AUTOMATIC` lists them beside `shell.run` for the same reason:
no autonomy mode grants them standing authority, so a human sees each one.
Scrolling is the single exception — it is auto, because scrolling cannot
activate a control, and an agent that must ask permission to look further
down a page is an agent nobody will leave switched on.

**2. A click says what it expects to hit, and is checked against reality
immediately before it lands.** See below; this is the part with actual
engineering in it.

**3. Nothing here reads the screen.** These tools act. Perception is
`perceive.py`, on its own channel, and keeping them apart means a turn that
only clicks does not become tainted by the clicking.

## The `expect` check, and the race it closes

The permission model's central rule is that no argument may resolve after the
prompt is built — the user must approve the thing that actually happens, not
a pattern that is expanded afterwards. Coordinates satisfy that trivially:
`x=412, y=300` is as literal as an argument gets.

But literal is not the same as *still true*. Between the moment the user reads
"click at 412,300" and the moment the event is posted, the window can move, a
sheet can drop down, a list can reorder, or a page can finish loading and
reflow. The coordinates are unchanged and now point at something else. This is
exactly the shape of the TOCTOU gap `safeio.py` closes for paths, arriving by
a different road: check, then act, with a gap in between.

It is closed the same way — by re-checking at the moment of use and refusing
on mismatch, rather than by trying to make the gap smaller:

    gui.click(x=412, y=300, expect="Submit")

`expect` is a literal argument, so it is in the prompt the user approved and
in the audit record. Immediately before the event is posted, the element
actually under that point is hit-tested and its descriptor compared. If the
button moved, the call refuses and reports both strings. The user approved
clicking Submit; they did not approve clicking whatever is at 412,300.

A caller that genuinely needs to click something with no accessibility
identity — a canvas, a game, a Chromium app that publishes nothing — passes
`blind=true` instead. That is an explicit argument, visible in the prompt and
the log, and not something a model can arrive at by omitting a field.
"""

from __future__ import annotations

from jarvis.broker import Broker, Grant
from jarvis.osadapter import current
from jarvis.osadapter.base import UIElement
from jarvis.provenance import Channel
from jarvis.servers.base import ToolServer

MAX_TYPE_LENGTH = 4000
MAX_SCROLL = 50


def verify(
    found: UIElement | None, expect: str, *, x: int, y: int
) -> str:
    """Compare what is at a point with what the caller said would be there.

    Returns "" to proceed, or the refusal text. Matching is a case-folded
    substring of the element's descriptor, which is lenient on purpose: an
    exact match would fail on every real interface, where a button's title
    carries whitespace, an ellipsis or a count. What it still catches is the
    case it exists for — the point now holding something else entirely.

    The refusal quotes both sides, and it quotes the descriptor built by the
    same function the check used, so the string in the message is the string
    that was compared.
    """
    if found is None:
        return (f"refused: nothing with an accessibility identity is at "
                f"{x},{y}, but the call expected {expect!r}. Either the window "
                f"moved since gui.inspect_tree, or this is a Chromium/Electron "
                f"surface that publishes no elements — pass blind=true to "
                f"click it anyway.")
    descriptor = found.descriptor()
    if expect.casefold() not in descriptor.casefold():
        return (f"refused: {x},{y} holds {descriptor!r}, not {expect!r}. "
                f"Nothing was clicked. Re-read the tree with gui.inspect_tree; "
                f"the interface moved between the approval and the click.")
    if not found.enabled:
        return (f"refused: {descriptor!r} is at {x},{y} as expected but is "
                f"disabled. Clicking it would do nothing and report success.")
    return ""


def build(broker: Broker) -> ToolServer:
    server = ToolServer("control", broker)
    adapter = current()

    def _blocked() -> str:
        permitted, why = adapter.input_permitted()
        return "" if permitted else f"refused: {why}"

    def _off_screen(x: int, y: int) -> str:
        """Refuse a point no display contains.

        This is the cheap guard that catches the expensive mistake. A capture
        of a Retina screen is 3024x1964 while every coordinate here is in the
        1512x982 point space, so a vision model reporting what it saw in the
        image produces coordinates roughly twice too large — which lands
        outside every display and is caught here by arithmetic rather than by
        the user noticing a click in the wrong place.
        """
        try:
            screens = adapter.displays()
        except Exception:  # noqa: BLE001 - a guard that cannot run must not block
            return ""
        if any(0 <= x < s.point_width and 0 <= y < s.point_height for s in screens):
            return ""
        widest = max(screens, key=lambda s: s.point_width, default=None)
        hint = ""
        if widest is not None and widest.scale > 1 and (
                x < widest.pixel_width and y < widest.pixel_height
                and (x >= widest.point_width or y >= widest.point_height)):
            hint = (f" That point is inside the {widest.pixel_width}x"
                    f"{widest.pixel_height} *pixel* frame but outside the "
                    f"{widest.point_width}x{widest.point_height} *point* frame "
                    f"— divide by {widest.scale:g}.")
        return (f"refused: {x},{y} is not on any display "
                f"({', '.join(f'{s.point_width}x{s.point_height}' for s in screens)})."
                + hint)

    def _point(args: dict, xk: str = "x", yk: str = "y") -> tuple[int, int]:
        return (int(args[xk]), int(args[yk]))

    def _checked(args: dict) -> tuple[str, int, int]:
        """Everything a click must satisfy before an event is posted."""
        x, y = _point(args)
        for refusal in (_blocked(), _off_screen(x, y)):
            if refusal:
                return (refusal, x, y)
        expect = str(args.get("expect") or "").strip()
        blind = bool(args.get("blind"))
        if not expect and not blind:
            return ((
                "refused: say what you expect to be at that point with "
                "`expect`, so the click can be checked against the screen "
                "immediately before it lands, or pass blind=true to click "
                "without that check. Omitting both is not a way to get a "
                "blind click."), x, y)
        if expect:
            return (verify(adapter.element_at(x, y), expect, x=x, y=y), x, y)
        return ("", x, y)

    _POINT_SCHEMA = {
        "type": "object",
        "properties": {
            "x": {"type": "integer", "description": "in points, not pixels"},
            "y": {"type": "integer", "description": "in points, not pixels"},
            "expect": {"type": "string",
                       "description": "what should be there, e.g. 'Submit'"},
            "blind": {"type": "boolean",
                      "description": "click without checking; needs no expect"},
        },
        "required": ["x", "y"],
    }

    def _report(action: str, x: int, y: int, args: dict) -> str:
        if args.get("expect"):
            return f"{action} on {str(args['expect'])!r} at {x},{y}"
        return f"{action} at {x},{y} without verifying what was there"

    # -- pointer ----------------------------------------------------------

    @server.tool(
        "gui.click",
        channel=Channel.TOOL_RESULT,
        writes=True,
        description=("Click once. Give `expect` with the element you believe is "
                     "at that point — it is re-checked against the screen "
                     "immediately before the click and refuses if the "
                     "interface moved."),
        schema=_POINT_SCHEMA,
    )
    def gui_click(grant: Grant) -> str:
        args = grant.consume()
        refusal, x, y = _checked(args)
        if refusal:
            return refusal
        adapter.click(x, y)
        return _report("clicked", x, y, args)

    @server.tool(
        "gui.double_click",
        channel=Channel.TOOL_RESULT,
        writes=True,
        description="Double-click, for opening an item rather than selecting it.",
        schema=_POINT_SCHEMA,
    )
    def gui_double_click(grant: Grant) -> str:
        args = grant.consume()
        refusal, x, y = _checked(args)
        if refusal:
            return refusal
        adapter.click(x, y, count=2)
        return _report("double-clicked", x, y, args)

    @server.tool(
        "gui.right_click",
        channel=Channel.TOOL_RESULT,
        writes=True,
        description=("Right-click to open a context menu. The menu that opens "
                     "is not read by this call — follow it with "
                     "gui.inspect_tree."),
        schema=_POINT_SCHEMA,
    )
    def gui_right_click(grant: Grant) -> str:
        args = grant.consume()
        refusal, x, y = _checked(args)
        if refusal:
            return refusal
        adapter.click(x, y, button="right")
        return _report("right-clicked", x, y, args)

    @server.tool(
        "gui.drag",
        channel=Channel.TOOL_RESULT,
        writes=True,
        description=("Press at one point, move, release at another. `expect` "
                     "is checked at the start point."),
        schema={"type": "object",
                "properties": {
                    "x": {"type": "integer"}, "y": {"type": "integer"},
                    "to_x": {"type": "integer"}, "to_y": {"type": "integer"},
                    "expect": {"type": "string"},
                    "blind": {"type": "boolean"}},
                "required": ["x", "y", "to_x", "to_y"]},
    )
    def gui_drag(grant: Grant) -> str:
        args = grant.consume()
        refusal, x, y = _checked(args)
        if refusal:
            return refusal
        to_x, to_y = _point(args, "to_x", "to_y")
        if (landing := _off_screen(to_x, to_y)):
            return landing
        adapter.drag(x, y, to_x, to_y)
        return f"dragged {x},{y} to {to_x},{to_y}"

    @server.tool(
        "gui.scroll",
        channel=Channel.TOOL_RESULT,
        writes=True,
        description=("Scroll at a point. Positive dy scrolls up, negative "
                     "down. Cannot activate a control, so this one does not "
                     "need approval."),
        schema={"type": "object",
                "properties": {
                    "x": {"type": "integer"}, "y": {"type": "integer"},
                    "dy": {"type": "integer", "description": "lines; negative is down"},
                    "dx": {"type": "integer"}},
                "required": ["x", "y"]},
    )
    def gui_scroll(grant: Grant) -> str:
        args = grant.consume()
        x, y = _point(args)
        for refusal in (_blocked(), _off_screen(x, y)):
            if refusal:
                return refusal
        dx = max(-MAX_SCROLL, min(MAX_SCROLL, int(args.get("dx") or 0)))
        dy = max(-MAX_SCROLL, min(MAX_SCROLL, int(args.get("dy") or 0)))
        if dx == 0 and dy == 0:
            return "refused: give dx or dy; scrolling by zero does nothing"
        return adapter.scroll(x, y, dx=dx, dy=dy)

    # -- keyboard ----------------------------------------------------------

    @server.tool(
        "gui.type_text",
        channel=Channel.TOOL_RESULT,
        writes=True,
        redact_args=("text",),
        description=("Type text wherever keyboard focus is. Give `expect` to "
                     "check the focused element first — text goes where focus "
                     "is, which is not necessarily where you last clicked."),
        schema={"type": "object",
                "properties": {
                    "text": {"type": "string"},
                    "expect": {"type": "string",
                               "description": "the focused element, e.g. 'Search'"},
                    "blind": {"type": "boolean"}},
                "required": ["text"]},
    )
    def gui_type_text(grant: Grant) -> str:
        args = grant.consume()
        if (blocked := _blocked()):
            return blocked
        text = str(args.get("text") or "")
        if not text:
            return "refused: nothing to type"
        if len(text) > MAX_TYPE_LENGTH:
            return (f"refused: {len(text)} characters is past the "
                    f"{MAX_TYPE_LENGTH} limit. Typing is one event per "
                    f"character and cannot be interrupted once started; write "
                    f"a file and open it instead.")
        expect = str(args.get("expect") or "").strip()
        if not expect and not bool(args.get("blind")):
            return ("refused: give `expect` naming the field you believe has "
                    "focus, or blind=true to type without checking. Typing "
                    "into the wrong field is not recoverable by this tool.")
        if expect:
            focused = adapter.focused_element()
            if focused is None:
                return (f"refused: nothing reports keyboard focus, but the "
                        f"call expected {expect!r}. Chromium and Electron apps "
                        f"often report none while still accepting typing — "
                        f"pass blind=true if that is the case here.")
            if expect.casefold() not in focused.descriptor().casefold():
                return (f"refused: focus is on {focused.descriptor()!r}, not "
                        f"{expect!r}. Nothing was typed.")
        adapter.type_text(text)
        # The text itself is deliberately absent. It is in the approval prompt
        # the user read, and its length and digest are in the audit log; a
        # transcript line echoing it back would put every password Jarvis was
        # ever asked to type into the conversation history as well.
        where = f" into {expect!r}" if expect else ""
        return f"typed {len(text)} characters{where}"

    @server.tool(
        "gui.hotkey",
        channel=Channel.TOOL_RESULT,
        writes=True,
        description=("Press a key combination, e.g. 'cmd+s' or 'escape'. This "
                     "reaches the whole machine, including actions Jarvis's "
                     "own tools would refuse."),
        schema={"type": "object",
                "properties": {"combination": {"type": "string"}},
                "required": ["combination"]},
    )
    def gui_hotkey(grant: Grant) -> str:
        args = grant.consume()
        if (blocked := _blocked()):
            return blocked
        combination = str(args.get("combination") or "").strip()
        if not combination:
            return "refused: name a key combination"
        return adapter.hotkey(combination)

    return server
