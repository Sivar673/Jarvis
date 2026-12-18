"""Looking at the machine: the screen, and the accessibility tree.

Two tools, both reads, both auto-tier — and the reason they are safe to run
unprompted is not that they are harmless. It is that they cannot act.

## Why these get their own channel

Every other untrusted channel in Jarvis names something it went and fetched:
`fs.read` names a path, `shell.run` names a command, a web fetch names a URL.
The screen names nothing. It holds whatever is in front of the user at the
moment of the call — a page they opened, a message that arrived mid-turn, a
notification from an app Jarvis has never heard of. Jarvis did not choose the
content and cannot attribute it.

So perception ingests on `Channel.SCREEN`, and the approval prompt for any
later confirm-tier action in the same turn names it as such. "Something on
your screen asked for this" is a different warning from "a file you read
asked for this", and the user should get the accurate one.

The consequence worth stating plainly: **a turn that has looked at the screen
is a tainted turn.** It cannot spend a standing grant on a confirm-tier
action, in any autonomy mode, including AUTONOMOUS. Reading the screen costs
the turn its standing authority, and that is the intended price — a model
that can be instructed by anything that renders a window must not also be
able to act on it without being asked.

Nothing in this module implements that. `TurnContext.requires_fresh_approval`
does, and it reaches that conclusion from the channel alone without knowing
this module exists. The test asserts the property rather than the wiring.

## The screenshot is a file, not context

`screen.capture` returns a path and a geometry, never bytes. Partly because
256KB of base64 would fill the transcript, but mainly because there is no
vision path in this build: no provider configured here reads images, so a
capture is for the user, for the HUD, and for the record of what Jarvis could
see when it clicked. The accessibility tree is what the *model* perceives.

That is also why capture still taints the turn. The pixels do not reach the
model today, but the taint attaches when the screen is read rather than when
it is interpreted — the earlier and safer of the two points, and the one that
does not need revisiting the day a vision provider is added.
"""

from __future__ import annotations

import time
from pathlib import Path

from jarvis.broker import Broker, Grant
from jarvis.osadapter import Unsupported, current
from jarvis.provenance import Channel
from jarvis.servers.base import ToolServer

CAPTURE_DIRECTORY = "captures"
KEEP_CAPTURES = 50
"""Older captures are pruned. A screenshot is a picture of whatever was on
the screen, which over a long session means a folder of them is a fuller
record of the user's day than anything else Jarvis writes. Keeping the last
fifty makes it a working buffer rather than an archive nobody chose to keep."""

MAX_TREE_DEPTH = 12
MAX_TREE_ELEMENTS = 600


def capture_directory(broker: Broker) -> Path:
    """Alongside the audit log, which is inside a declared root.

    Jarvis chooses this path; the model never supplies it. A screenshot's
    filename carries no information the model needs to decide, and making it
    an argument would turn every capture into an arbitrary PNG write inside
    the roots for no gain.
    """
    return broker.config.audit_path.parent / CAPTURE_DIRECTORY


def _prune(directory: Path, keep: int = KEEP_CAPTURES) -> int:
    existing = sorted(directory.glob("*.png"), key=lambda p: p.name)
    removed = 0
    for stale in existing[:-keep] if keep else existing:
        try:
            stale.unlink()
            removed += 1
        except OSError:
            continue
    return removed


def build(broker: Broker) -> ToolServer:
    server = ToolServer("perceive", broker)
    adapter = current()

    def _refuse_if_blind() -> str:
        permitted, why = adapter.input_permitted()
        return "" if permitted else f"refused: {why}"

    @server.tool(
        "screen.capture",
        channel=Channel.SCREEN,
        description=(
            "Save a PNG of the screen and report where it is and what "
            "geometry it was taken in. Returns a file path, not an image: "
            "nothing in this build reads pixels back into the conversation, "
            "so use gui.inspect_tree to find out what is on screen. Taints "
            "the turn."),
        schema={"type": "object",
                "properties": {
                    "display": {"type": "integer",
                                "description": "which display; omit for the main one"},
                    "region": {"type": "array", "items": {"type": "integer"},
                               "description": "x, y, width, height in points"}}},
    )
    def screen_capture(grant: Grant) -> str:
        args = grant.consume()
        region = args.get("region")
        if region is not None:
            if len(region) != 4:
                return (f"refused: region takes exactly x, y, width, height; "
                        f"got {len(region)} value(s)")
            region = tuple(int(v) for v in region)

        directory = capture_directory(broker)
        directory.mkdir(parents=True, exist_ok=True)
        destination = directory / f"{time.strftime('%Y%m%d-%H%M%S')}-{int(time.time() * 1000) % 1000:03d}.png"

        display = args.get("display")
        taken = adapter.capture_screen(
            str(destination),
            display=None if display is None else int(display),
            region=region,
        )
        pruned = _prune(directory)
        size = destination.stat().st_size

        return "\n".join(filter(None, [
            f"saved {destination}",
            f"{size / 1024:.0f} KB, {taken.pixel_width}x{taken.pixel_height} pixels",
            f"covering {taken.point_width}x{taken.point_height} points "
            f"(scale {taken.scale:g})",
            # Said every time, because the 2x mistake is invisible until a
            # click lands in the wrong place, and by then the transcript is
            # the only place to catch it.
            "coordinates for gui.* are in points, not pixels",
            f"pruned {pruned} older capture(s)" if pruned else "",
        ]))

    @server.tool(
        "screen.displays",
        channel=Channel.TOOL_RESULT,
        description="List displays with their point and pixel dimensions.",
        schema={"type": "object", "properties": {}},
    )
    def screen_displays(grant: Grant) -> str:
        grant.consume()
        return "\n".join(d.describe() for d in adapter.displays())

    @server.tool(
        "gui.inspect_tree",
        channel=Channel.SCREEN,
        description=(
            "Read the accessibility tree of an application's windows: every "
            "element with its role, title, value and on-screen rectangle in "
            "points. This is how to find out what is on screen and where to "
            "click. Native applications report fully; Chromium and Electron "
            "apps (Chrome, VS Code, Slack) report their window frame and "
            "almost nothing inside it, so use browser.* for web pages. "
            "Taints the turn."),
        schema={"type": "object",
                "properties": {
                    "app": {"type": "string",
                            "description": "application name; omit for frontmost"},
                    "depth": {"type": "integer", "description": "default 6"},
                    "limit": {"type": "integer", "description": "default 400"}}},
    )
    def gui_inspect_tree(grant: Grant) -> str:
        args = grant.consume()
        if (blind := _refuse_if_blind()):
            return blind
        depth = min(int(args.get("depth") or 6), MAX_TREE_DEPTH)
        limit = min(int(args.get("limit") or 400), MAX_TREE_ELEMENTS)
        app = args.get("app")
        elements = adapter.ui_tree(str(app) if app else None, depth=depth, limit=limit)
        if not elements:
            owner = f"{app}" if app else "the frontmost application"
            return (f"{owner} reports no accessibility elements. Either it has "
                    f"no open window, or it is a Chromium/Electron application "
                    f"that does not publish its contents — browser.* reads web "
                    f"pages properly.")
        header = f"{elements[0].app}: {len(elements)} element(s), depth {depth}"
        lines = [header, *(e.describe() for e in elements)]
        if len(elements) >= limit:
            lines.append(f"… stopped at the limit of {limit}; raise `limit` or "
                         f"narrow with `depth`")
        return "\n".join(lines)

    @server.tool(
        "gui.focused",
        channel=Channel.SCREEN,
        description=(
            "What currently has keyboard focus. Check this before "
            "gui.type_text: text goes where focus is, not where the mouse is."),
        schema={"type": "object", "properties": {}},
    )
    def gui_focused(grant: Grant) -> str:
        grant.consume()
        if (blind := _refuse_if_blind()):
            return blind
        element = adapter.focused_element()
        if element is None:
            return ("nothing reports keyboard focus. Chromium and Electron "
                    "applications commonly report none even while accepting "
                    "typing, so this is not proof that typing would go nowhere.")
        x, y, w, h = element.bounds
        return f"{element.app}: {element.descriptor()} @{x},{y} {w}x{h}"

    return server
