"""macOS adapter. AppleScript for application control, pbcopy/pbpaste for the
clipboard, `open` for files.

AppleScript is used rather than PyObjC for the application verbs because it
needs no extra dependency and no entitlement beyond Automation, and because
`osascript` fails with a readable message when permission is missing instead
of returning a null the caller has to interpret.

Every argument that reaches `osascript` is passed as a separate `argv` entry
and read inside the script via `item N of argv` — never interpolated into the
script text. An application name is model-controlled, and string-building a
script from it is how `"Safari" & (do shell script "rm -rf ~")` ends up
executing.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from typing import Any

from jarvis.osadapter.base import (
    DisplayInfo,
    OSAdapter,
    UIElement,
    Unsupported,
    WindowInfo,
)

TIMEOUT = 15.0


def _osascript(script: str, *arguments: str) -> str:
    """Run AppleScript with arguments passed out-of-band, never interpolated."""
    result = subprocess.run(
        ["osascript", "-e", script, *arguments],
        capture_output=True, text=True, timeout=TIMEOUT,
    )
    if result.returncode != 0:
        detail = (result.stderr or "").strip().splitlines()
        message = detail[-1] if detail else f"exit {result.returncode}"
        if "Not authorized" in message or "-1743" in message:
            raise PermissionError(
                "macOS refused this: grant Automation (and Accessibility, for "
                "window control) to the app running Jarvis in System Settings "
                "> Privacy & Security.")
        raise OSError(message)
    return result.stdout.strip()


# ---------------------------------------------------------------------------
# Perception and synthetic input.
#
# AppleScript stops being the right tool here and the code below says why.
# System Events can click a point but cannot right-click one, cannot scroll,
# and has no hit-testing at all — "what is under 700,400?" is not a question
# it can answer. The accessibility API can, so perception and input go
# through the frameworks directly: ApplicationServices for the AX tree and
# Quartz for CGEvent.
#
# The trade is an import. Both are pyobjc wheels declared for darwin only in
# pyproject.toml, and both are loaded lazily, so a machine without them gets
# `Unsupported` naming the missing package rather than an ImportError at
# startup that stops the whole assistant.
#
# ## What this cannot see
#
# Chromium and Electron expose their window chrome and little else. Measured
# on this machine: Finder gives 122 elements for one window, Chrome gives its
# toolbar and address field, and the Claude desktop app gives seven nested
# AXGroups covering the entire window with no content inside them. Asking
# Chromium to build the full tree — setting `AXManualAccessibility` — is
# refused outright (-25205), so there is nothing to switch on.
#
# What that means in practice: `gui.inspect_tree` sees native applications
# properly, sees the frame of a Chromium one, and sees nothing of what is
# drawn inside it.
#
# That is not worked around, because there is a better answer for exactly
# that case: web content is reached through `browser.*`, which drives its own
# browser and reads the real DOM. The division is therefore deliberate —
# `gui.*` for native applications, `browser.*` for the web — and the tool
# descriptions say so, because a model that does not know this would call
# `gui.inspect_tree` on a web page, get nothing, and conclude the screen is
# blank.
# ---------------------------------------------------------------------------

_AX_ATTRIBUTES = ("AXRole", "AXTitle", "AXValue", "AXDescription", "AXEnabled")

_KEYCODES = {
    "a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6, "x": 7, "c": 8,
    "v": 9, "b": 11, "q": 12, "w": 13, "e": 14, "r": 15, "y": 16, "t": 17,
    "1": 18, "2": 19, "3": 20, "4": 21, "6": 22, "5": 23, "=": 24, "9": 25,
    "7": 26, "-": 27, "8": 28, "0": 29, "]": 30, "o": 31, "u": 32, "[": 33,
    "i": 34, "p": 35, "l": 37, "j": 38, "'": 39, "k": 40, ";": 41,
    "\\": 42, ",": 43, "/": 44, "n": 45, "m": 46, ".": 47, "`": 50,
    "return": 36, "enter": 36, "tab": 48, "space": 49, "delete": 51,
    "backspace": 51, "escape": 53, "esc": 53, "forward_delete": 117,
    "home": 115, "end": 119, "pageup": 116, "pagedown": 121,
    "left": 123, "right": 124, "down": 125, "up": 126,
    "f1": 122, "f2": 120, "f3": 99, "f4": 118, "f5": 96, "f6": 97,
    "f7": 98, "f8": 100, "f9": 101, "f10": 109, "f11": 103, "f12": 111,
}

_MODIFIER_ALIASES = {
    "cmd": "command", "command": "command", "meta": "command", "super": "command",
    "ctrl": "control", "control": "control",
    "alt": "option", "opt": "option", "option": "option",
    "shift": "shift", "fn": "function",
}


def _quartz():
    try:
        import Quartz
    except ImportError:  # pragma: no cover - declared for darwin in pyproject
        raise Unsupported(
            "synthetic input (pyobjc-framework-Quartz is not installed)") from None
    return Quartz


def _appservices():
    try:
        import ApplicationServices
    except ImportError:  # pragma: no cover - declared for darwin in pyproject
        raise Unsupported(
            "the accessibility tree "
            "(pyobjc-framework-ApplicationServices is not installed)") from None
    return ApplicationServices


def _workspace():
    try:
        from AppKit import NSWorkspace
    except ImportError:  # pragma: no cover - declared for darwin in pyproject
        raise Unsupported(
            "listing applications (pyobjc-framework-Cocoa is not installed)"
        ) from None
    return NSWorkspace.sharedWorkspace()


def _attr(element: Any, name: str) -> Any:
    """One AX attribute, or None.

    Errors are flattened to None deliberately: -25205 ("no such attribute")
    is the normal answer for most attributes on most elements, and a tree walk
    that distinguished it from -25212 ("the app stopped responding") would
    spend its time on a difference no caller acts on. The difference that
    matters — "this process may not read the tree at all" — is asked once,
    up front, by `input_permitted`.
    """
    services = _appservices()
    err, value = services.AXUIElementCopyAttributeValue(element, name, None)
    return value if err == 0 else None


def _geometry(element: Any) -> tuple[int, int, int, int]:
    services = _appservices()
    position, size = _attr(element, "AXPosition"), _attr(element, "AXSize")
    if position is None or size is None:
        return (0, 0, 0, 0)
    ok_p, point = services.AXValueGetValue(position, services.kAXValueCGPointType, None)
    ok_s, extent = services.AXValueGetValue(size, services.kAXValueCGSizeType, None)
    if not (ok_p and ok_s):
        return (0, 0, 0, 0)
    return (int(point.x), int(point.y), int(extent.width), int(extent.height))


def _dimensions(text: str) -> tuple[int, int]:
    """Pull "3024 x 1964" out of a system_profiler field.

    The resolution field carries a refresh rate too ("1512 x 982 @ 120.00Hz"),
    so this takes the first two integers and ignores the rest rather than
    splitting on a format that varies by display.
    """
    numbers = re.findall(r"\d+", text)
    if len(numbers) < 2:
        return (0, 0)
    return (int(numbers[0]), int(numbers[1]))


def _chunks(text: str, size: int):
    for start in range(0, len(text), size):
        yield text[start:start + size]


def _parse_combination(combination: str) -> tuple[tuple[str, ...], str]:
    """"cmd+shift+4" -> (("command", "shift"), "4").

    Raises rather than dropping an unknown part. A hotkey with a modifier this
    does not recognise would otherwise fire without it — "cmd+shift+delete"
    quietly becoming "cmd+delete" is a different and possibly destructive
    keystroke, and the model would be told it succeeded.
    """
    parts = [p.strip().casefold() for p in combination.split("+") if p.strip()]
    if not parts:
        raise Unsupported("an empty key combination")
    *modifier_parts, key = parts
    modifiers: list[str] = []
    for part in modifier_parts:
        if part not in _MODIFIER_ALIASES:
            raise Unsupported(
                f"modifier {part!r} (known: "
                f"{', '.join(sorted(set(_MODIFIER_ALIASES)))})")
        canonical = _MODIFIER_ALIASES[part]
        if canonical not in modifiers:
            modifiers.append(canonical)
    if key not in _KEYCODES:
        raise Unsupported(
            f"key {key!r}; name it as one of "
            f"{', '.join(sorted(k for k in _KEYCODES if len(k) > 1))}, or a "
            f"single character")
    return (tuple(modifiers), key)


class MacAdapter(OSAdapter):
    name = "macos"

    def launch_app(self, name: str) -> str:
        _osascript('on run argv\ntell application (item 1 of argv) to activate\nend run',
                   name)
        return f"launched {name}"

    def open_path(self, path: str) -> str:
        result = subprocess.run(["open", "--", path], capture_output=True,
                                text=True, timeout=TIMEOUT)
        if result.returncode != 0:
            raise OSError((result.stderr or "could not open").strip())
        return f"opened {path}"

    def quit_app(self, name: str) -> str:
        _osascript('on run argv\ntell application (item 1 of argv) to quit\nend run',
                   name)
        return f"asked {name} to quit"

    def running_apps(self) -> list[str]:
        out = _osascript(
            'tell application "System Events" to get name of '
            '(every process whose background only is false)')
        return sorted(part.strip() for part in out.split(",") if part.strip())

    def list_windows(self) -> list[WindowInfo]:
        # One script rather than one per app: a round trip to System Events
        # costs ~40ms and a machine with twenty apps open would spend a
        # second of it.
        script = '''
        set output to ""
        tell application "System Events"
          set frontApp to name of first application process whose frontmost is true
          repeat with proc in (every application process whose background only is false)
            set procName to name of proc
            try
              repeat with win in (every window of proc)
                set p to position of win
                set s to size of win
                set output to output & procName & "\\t" & (name of win) & "\\t" & ¬
                  (item 1 of p) & "\\t" & (item 2 of p) & "\\t" & ¬
                  (item 1 of s) & "\\t" & (item 2 of s) & "\\t" & ¬
                  (procName is equal to frontApp) & "\\n"
              end repeat
            end try
          end repeat
        end tell
        return output
        '''
        windows: list[WindowInfo] = []
        for index, line in enumerate(_osascript(script).splitlines()):
            parts = line.split("\t")
            if len(parts) < 7:
                continue
            app, title, x, y, w, h, front = parts[:7]
            try:
                bounds = (int(x), int(y), int(w), int(h))
            except ValueError:
                bounds = (0, 0, 0, 0)
            windows.append(WindowInfo(
                handle=f"w{index}", title=title, app=app, bounds=bounds,
                focused=front.strip().lower() == "true"))
        return windows

    def focus_window(self, handle: str) -> str:
        windows = {w.handle: w for w in self.list_windows()}
        target = windows.get(handle)
        if target is None:
            raise Unsupported(f"no window with handle {handle!r}")
        _osascript('on run argv\ntell application (item 1 of argv) to activate\nend run',
                   target.app)
        return f"focused {target.app} — {target.title}"

    def notify(self, title: str, body: str) -> str:
        _osascript(
            'on run argv\ndisplay notification (item 2 of argv) '
            'with title (item 1 of argv)\nend run', title, body)
        return "notification shown"

    def clipboard_read(self) -> str:
        result = subprocess.run(["pbpaste"], capture_output=True, text=True,
                                timeout=TIMEOUT)
        return result.stdout

    def clipboard_write(self, text: str) -> str:
        subprocess.run(["pbcopy"], input=text, text=True, timeout=TIMEOUT,
                       check=True)
        return f"copied {len(text)} characters"

    # -- perception -------------------------------------------------------

    def input_permitted(self) -> tuple[bool, str]:
        services = _appservices()
        if services.AXIsProcessTrusted():
            return (True, "")
        return (False, (
            "macOS has not granted Accessibility to the process running Jarvis. "
            "Without it the accessibility tree reads as empty and synthetic "
            "input is silently dropped — neither fails loudly, which is why "
            "this is checked up front. Grant it in System Settings > Privacy & "
            "Security > Accessibility, then restart Jarvis."))

    def displays(self) -> list[DisplayInfo]:
        """Both coordinate spaces, read from system_profiler.

        `system_profiler SPDisplaysDataType -json` answers in ~0.3s and gives
        the pixel and point sizes together. The AppleScript route — asking
        Finder for the bounds of the desktop window — took 4.4s on this
        machine, needs an Automation grant, and only describes the main
        display. Measured, not assumed.
        """
        raw = subprocess.run(
            ["system_profiler", "SPDisplaysDataType", "-json"],
            capture_output=True, text=True, timeout=TIMEOUT,
        )
        if raw.returncode != 0:
            raise OSError((raw.stderr or "could not read display info").strip())
        try:
            cards = json.loads(raw.stdout).get("SPDisplaysDataType", [])
        except json.JSONDecodeError as exc:
            raise OSError(f"could not parse display info: {exc}") from None

        found: list[DisplayInfo] = []
        for card in cards:
            for screen in card.get("spdisplays_ndrvs", []):
                pixels = _dimensions(screen.get("_spdisplays_pixels", ""))
                points = _dimensions(screen.get("_spdisplays_resolution", ""))
                if pixels == (0, 0):
                    continue
                if points == (0, 0):
                    # A non-Retina display reports no separate point size
                    # because the two spaces coincide.
                    points = pixels
                found.append(DisplayInfo(
                    index=len(found),
                    pixel_width=pixels[0], pixel_height=pixels[1],
                    point_width=points[0], point_height=points[1],
                    main=screen.get("spdisplays_main") == "spdisplays_yes",
                ))
        if not found:
            raise OSError("no displays reported")
        return found

    def capture_screen(
        self,
        destination: str,
        *,
        display: int | None = None,
        region: tuple[int, int, int, int] | None = None,
    ) -> DisplayInfo:
        command = ["screencapture", "-x", "-t", "png"]
        screens = self.displays()
        chosen = next((s for s in screens if s.index == display), None) if display \
            is not None else next((s for s in screens if s.main), screens[0])
        if chosen is None:
            raise Unsupported(
                f"no display {display}; this machine has {len(screens)}")
        if display is not None:
            # screencapture numbers displays from 1.
            command += ["-D", str(chosen.index + 1)]
        if region is not None:
            x, y, w, h = region
            if w <= 0 or h <= 0:
                raise Unsupported(f"region {w}x{h} has no area")
            command += ["-R", f"{x},{y},{w},{h}"]
        command += ["--", destination]

        result = subprocess.run(command, capture_output=True, text=True,
                                timeout=TIMEOUT)
        if result.returncode != 0:
            detail = (result.stderr or "").strip() or f"exit {result.returncode}"
            if "not authorized" in detail.casefold() or "cannot run" in detail.casefold():
                raise PermissionError(
                    "macOS refused the capture: grant Screen Recording to the "
                    "app running Jarvis in System Settings > Privacy & "
                    "Security, then restart it.")
            raise OSError(detail)
        if not os.path.exists(destination):
            # screencapture exits 0 when the user cancels an interactive
            # capture, and -x should make that impossible; if the file is
            # missing anyway, saying so beats returning geometry for a
            # screenshot that is not there.
            raise OSError("screencapture reported success but wrote no file")
        if region is not None:
            x, y, w, h = region
            return DisplayInfo(
                index=chosen.index,
                pixel_width=int(w * chosen.scale), pixel_height=int(h * chosen.scale),
                point_width=w, point_height=h, main=chosen.main,
            )
        return chosen

    def ui_tree(
        self, app: str | None = None, *, depth: int = 6, limit: int = 400
    ) -> list[UIElement]:
        services = _appservices()
        name, pid = self._target_app(app)
        root = services.AXUIElementCreateApplication(pid)
        windows = _attr(root, "AXWindows") or []

        found: list[UIElement] = []

        def walk(element: Any, level: int) -> None:
            if len(found) >= limit:
                return
            role = str(_attr(element, "AXRole") or "AXUnknown")
            title = _attr(element, "AXTitle") or _attr(element, "AXDescription") or ""
            value = _attr(element, "AXValue")
            enabled = _attr(element, "AXEnabled")
            found.append(UIElement(
                ref=f"e{len(found)}",
                role=role,
                title=str(title),
                value="" if value is None else str(value)[:120],
                bounds=_geometry(element),
                app=name,
                enabled=True if enabled is None else bool(enabled),
                depth=level,
            ))
            if level >= depth:
                return
            for child in (_attr(element, "AXChildren") or []):
                walk(child, level + 1)

        for window in windows:
            walk(window, 0)
        return found

    def element_at(self, x: int, y: int) -> UIElement | None:
        """True hit-testing, not a bounds search over a tree.

        `AXUIElementCopyElementAtPosition` asks the window server what is
        actually on top at that point, so an element hidden behind a sheet or
        clipped by a scroll view answers correctly. Walking `ui_tree` and
        picking the smallest box containing the point would get overlapping
        and occluded elements wrong, which is precisely the case a click
        verification exists to catch.
        """
        services = _appservices()
        system = services.AXUIElementCreateSystemWide()
        err, element = services.AXUIElementCopyElementAtPosition(
            system, float(x), float(y), None)
        if err != 0 or element is None:
            return None
        title = _attr(element, "AXTitle") or _attr(element, "AXDescription") or ""
        value = _attr(element, "AXValue")
        enabled = _attr(element, "AXEnabled")
        return UIElement(
            ref="hit",
            role=str(_attr(element, "AXRole") or "AXUnknown"),
            title=str(title),
            value="" if value is None else str(value)[:120],
            bounds=_geometry(element),
            app=self._owner_at(x, y),
            enabled=True if enabled is None else bool(enabled),
        )

    def focused_element(self) -> UIElement | None:
        """Asked of the frontmost application, not of the system.

        `AXFocusedUIElement` on the system-wide element answers -25204 on this
        machine while the same attribute on the frontmost application element
        answers correctly — verified against Chrome and Finder. The system-wide
        element is the documented route and it is the one that does not work,
        which is worth a sentence so the next reader does not "simplify" it
        back.
        """
        services = _appservices()
        name, pid = self._target_app(None)
        element = _attr(services.AXUIElementCreateApplication(pid),
                        "AXFocusedUIElement")
        if element is None:
            return None
        title = _attr(element, "AXTitle") or _attr(element, "AXDescription") or ""
        value = _attr(element, "AXValue")
        bounds = _geometry(element)
        return UIElement(
            ref="focus",
            role=str(_attr(element, "AXRole") or "AXUnknown"),
            title=str(title),
            value="" if value is None else str(value)[:120],
            bounds=bounds,
            app=name,
        )

    def _target_app(self, app: str | None) -> tuple[str, int]:
        workspace = _workspace()
        if app is None:
            front = workspace.frontmostApplication()
            if front is None:
                raise Unsupported("no frontmost application")
            return (str(front.localizedName()), int(front.processIdentifier()))
        wanted = app.casefold()
        for running in workspace.runningApplications():
            name = str(running.localizedName() or "")
            if name.casefold() == wanted:
                return (name, int(running.processIdentifier()))
        raise Unsupported(f"no running application named {app!r}")

    def _owner_at(self, x: int, y: int) -> str:
        """Which application owns the topmost window over a point."""
        quartz = _quartz()
        listing = quartz.CGWindowListCopyWindowInfo(
            quartz.kCGWindowListOptionOnScreenOnly, quartz.kCGNullWindowID) or []
        for window in listing:
            bounds = window.get("kCGWindowBounds") or {}
            left, top = bounds.get("X", 0), bounds.get("Y", 0)
            if (left <= x < left + bounds.get("Width", 0)
                    and top <= y < top + bounds.get("Height", 0)):
                return str(window.get("kCGWindowOwnerName") or "")
        return ""

    # -- synthetic input ----------------------------------------------------

    def click(self, x: int, y: int, *, button: str = "left", count: int = 1) -> str:
        quartz = _quartz()
        try:
            down, up, which = {
                "left": (quartz.kCGEventLeftMouseDown, quartz.kCGEventLeftMouseUp,
                         quartz.kCGMouseButtonLeft),
                "right": (quartz.kCGEventRightMouseDown, quartz.kCGEventRightMouseUp,
                          quartz.kCGMouseButtonRight),
            }[button]
        except KeyError:
            raise Unsupported(f"mouse button {button!r}") from None

        for click_number in range(1, count + 1):
            for kind in (down, up):
                event = quartz.CGEventCreateMouseEvent(None, kind, (x, y), which)
                # Without this a "double click" is two separate single clicks
                # as far as every application is concerned, because the click
                # count lives on the event, not in the timing.
                quartz.CGEventSetIntegerValueField(
                    event, quartz.kCGMouseEventClickState, click_number)
                quartz.CGEventPost(quartz.kCGHIDEventTap, event)
            time.sleep(0.01)
        return f"{button} click x{count} at {x},{y}"

    def drag(self, x1: int, y1: int, x2: int, y2: int) -> str:
        quartz = _quartz()
        left = quartz.kCGMouseButtonLeft

        def post(kind: int, x: int, y: int) -> None:
            quartz.CGEventPost(
                quartz.kCGHIDEventTap,
                quartz.CGEventCreateMouseEvent(None, kind, (x, y), left))

        post(quartz.kCGEventMouseMoved, x1, y1)
        post(quartz.kCGEventLeftMouseDown, x1, y1)
        # Interpolated rather than one jump: a drag that teleports is not a
        # drag to a view tracking mouse movement, and lists that reorder on
        # hover never see the hover.
        steps = 12
        for step in range(1, steps + 1):
            post(quartz.kCGEventLeftMouseDragged,
                 int(x1 + (x2 - x1) * step / steps),
                 int(y1 + (y2 - y1) * step / steps))
            time.sleep(0.012)
        post(quartz.kCGEventLeftMouseUp, x2, y2)
        return f"dragged {x1},{y1} to {x2},{y2}"

    def scroll(self, x: int, y: int, *, dx: int = 0, dy: int = 0) -> str:
        quartz = _quartz()
        quartz.CGEventPost(
            quartz.kCGHIDEventTap,
            quartz.CGEventCreateMouseEvent(
                None, quartz.kCGEventMouseMoved, (x, y), quartz.kCGMouseButtonLeft))
        event = quartz.CGEventCreateScrollWheelEvent(
            None, quartz.kCGScrollEventUnitLine, 2, dy, dx)
        quartz.CGEventPost(quartz.kCGHIDEventTap, event)
        return f"scrolled dx={dx} dy={dy} at {x},{y}"

    def type_text(self, text: str) -> str:
        """Unicode straight onto the event, not a keycode lookup.

        `CGEventKeyboardSetUnicodeString` means there is no keymap to be wrong
        about: emoji, accents and a Dvorak layout all type correctly, and
        there is no character this refuses. A keycode table would have to be
        right about the user's active layout, which it cannot be.
        """
        quartz = _quartz()
        for chunk in _chunks(text, 16):
            for state in (True, False):
                event = quartz.CGEventCreateKeyboardEvent(None, 0, state)
                quartz.CGEventKeyboardSetUnicodeString(event, len(chunk), chunk)
                quartz.CGEventPost(quartz.kCGHIDEventTap, event)
            time.sleep(0.008)
        return f"typed {len(text)} characters"

    def hotkey(self, combination: str) -> str:
        quartz = _quartz()
        modifiers, key = _parse_combination(combination)
        flags = 0
        for modifier in modifiers:
            flags |= {
                "command": quartz.kCGEventFlagMaskCommand,
                "shift": quartz.kCGEventFlagMaskShift,
                "option": quartz.kCGEventFlagMaskAlternate,
                "control": quartz.kCGEventFlagMaskControl,
                "function": quartz.kCGEventFlagMaskSecondaryFn,
            }[modifier]
        code = _KEYCODES[key]
        for state in (True, False):
            event = quartz.CGEventCreateKeyboardEvent(None, code, state)
            quartz.CGEventSetFlags(event, flags)
            quartz.CGEventPost(quartz.kCGHIDEventTap, event)
            time.sleep(0.01)
        return f"pressed {'+'.join([*modifiers, key])}"

    def info(self) -> dict[str, Any]:
        base = super().info()
        base["adapter"] = self.name
        return base
