"""The interface every platform adapter implements.

Methods raise `Unsupported` rather than returning None or an empty list when
a platform cannot do something. A tool that gets an empty window list has to
guess whether there are no windows or no support; one that gets a refusal
naming the platform can say so to the user.
"""

from __future__ import annotations

import platform
from dataclasses import dataclass
from typing import Any

from jarvis.errors import JarvisError


class Unsupported(JarvisError):
    """This platform cannot do this. Names the platform in the message."""

    def __init__(self, what: str):
        super().__init__(
            f"{what} is not supported on {platform.system() or 'this platform'}")


@dataclass(frozen=True)
class WindowInfo:
    handle: str
    """Opaque, platform-specific. Passed back to focus/move/close."""

    title: str
    app: str
    bounds: tuple[int, int, int, int] = (0, 0, 0, 0)
    """x, y, width, height in logical points."""

    focused: bool = False

    def describe(self) -> str:
        x, y, w, h = self.bounds
        mark = "*" if self.focused else " "
        return f"{mark} [{self.handle}] {self.app} — {self.title} ({w}x{h} at {x},{y})"


@dataclass(frozen=True)
class DisplayInfo:
    """One screen, in both coordinate systems it has.

    Keeping these apart is not pedantry. On a Retina display the captured PNG
    is 3024x1964 while every coordinate the accessibility API and the input
    API speak is in the 1512x982 space. A vision model reading the image and
    reporting "the button is at 1400, 800" is describing a point that, taken
    literally, lands halfway across the screen. Anything that converts between
    the two reads `scale` from here rather than assuming 2.
    """

    index: int
    pixel_width: int
    pixel_height: int
    point_width: int
    point_height: int
    main: bool = False

    @property
    def scale(self) -> float:
        return (self.pixel_width / self.point_width) if self.point_width else 1.0

    def describe(self) -> str:
        mark = "*" if self.main else " "
        return (f"{mark} display {self.index}: {self.point_width}x{self.point_height} "
                f"points, {self.pixel_width}x{self.pixel_height} pixels "
                f"(scale {self.scale:g})")


@dataclass(frozen=True)
class UIElement:
    """One node of an accessibility tree.

    `ref` is positional and lives only as long as the tree that produced it.
    It is deliberately not a handle the executor can act on later: an index
    into a tree read three seconds ago is the stalest possible way to name a
    button. Coordinates are what the input API takes, and `descriptor` is what
    a click's `expect` is checked against.
    """

    ref: str
    role: str
    title: str = ""
    value: str = ""
    bounds: tuple[int, int, int, int] = (0, 0, 0, 0)
    app: str = ""
    enabled: bool = True
    depth: int = 0
    actions: tuple[str, ...] = ()

    @property
    def centre(self) -> tuple[int, int]:
        x, y, w, h = self.bounds
        return (x + w // 2, y + h // 2)

    def contains(self, x: int, y: int) -> bool:
        bx, by, w, h = self.bounds
        return bx <= x < bx + w and by <= y < by + h

    def descriptor(self) -> str:
        """The one string `expect` is matched against, and the one reported
        back after a click. Both sides read the same function on purpose: a
        refusal that quotes a differently-built string than the check used is
        a refusal nobody can act on."""
        role = self.role.removeprefix("AX")
        parts = [role]
        if self.title:
            parts.append(f'"{self.title}"')
        if self.value and self.value != self.title:
            parts.append(f"={self.value[:60]}")
        if not self.enabled:
            parts.append("(disabled)")
        return " ".join(parts)

    def describe(self) -> str:
        x, y, w, h = self.bounds
        indent = "  " * self.depth
        return f"{indent}[{self.ref}] {self.descriptor()} @{x},{y} {w}x{h}"


class OSAdapter:
    """Default implementation: refuses everything, politely."""

    name = "unsupported"

    # -- applications ----------------------------------------------------

    def launch_app(self, name: str) -> str:
        raise Unsupported("launching applications")

    def open_path(self, path: str) -> str:
        raise Unsupported("opening files with their default application")

    def quit_app(self, name: str) -> str:
        raise Unsupported("quitting applications")

    def running_apps(self) -> list[str]:
        raise Unsupported("listing applications")

    # -- windows ----------------------------------------------------------

    def list_windows(self) -> list[WindowInfo]:
        raise Unsupported("listing windows")

    def focus_window(self, handle: str) -> str:
        raise Unsupported("focusing a window")

    # -- notifications ----------------------------------------------------

    def notify(self, title: str, body: str) -> str:
        raise Unsupported("native notifications")

    # -- clipboard --------------------------------------------------------

    def clipboard_read(self) -> str:
        raise Unsupported("reading the clipboard")

    def clipboard_write(self, text: str) -> str:
        raise Unsupported("writing the clipboard")

    # -- perception -------------------------------------------------------

    def displays(self) -> list[DisplayInfo]:
        raise Unsupported("enumerating displays")

    def capture_screen(
        self,
        destination: str,
        *,
        display: int | None = None,
        region: tuple[int, int, int, int] | None = None,
    ) -> DisplayInfo:
        """Write a PNG to `destination`; return the geometry it was taken in.

        Returns the display rather than the bytes. The bytes are large, they
        are not text, and nothing upstream of here can put an image into a
        transcript — so handing them back would only invite a caller to
        base64 them into the model's context. The file is the artefact.
        """
        raise Unsupported("capturing the screen")

    def ui_tree(
        self, app: str | None = None, *, depth: int = 6, limit: int = 400
    ) -> list[UIElement]:
        """Flattened accessibility tree, pre-order, bounded by depth and count."""
        raise Unsupported("reading the accessibility tree")

    def element_at(self, x: int, y: int) -> UIElement | None:
        """Hit-test one point. None means nothing there, not an error."""
        raise Unsupported("hit-testing the accessibility tree")

    def focused_element(self) -> UIElement | None:
        """Whatever has keyboard focus right now, or None.

        The counterpart to `element_at` for typing: a click names a point, but
        text goes wherever focus happens to be, and that is the one thing the
        caller cannot see in a screenshot.
        """
        raise Unsupported("reading keyboard focus")

    # -- synthetic input ----------------------------------------------------

    def click(self, x: int, y: int, *, button: str = "left", count: int = 1) -> str:
        raise Unsupported("synthetic mouse input")

    def drag(self, x1: int, y1: int, x2: int, y2: int) -> str:
        raise Unsupported("synthetic mouse input")

    def scroll(self, x: int, y: int, *, dx: int = 0, dy: int = 0) -> str:
        raise Unsupported("synthetic scroll input")

    def type_text(self, text: str) -> str:
        raise Unsupported("synthetic keyboard input")

    def hotkey(self, combination: str) -> str:
        raise Unsupported("synthetic keyboard input")

    def input_permitted(self) -> tuple[bool, str]:
        """Whether this process may read the UI and send input, and why not.

        A separate question from whether the platform supports it, and it has
        to be askable *before* acting: on macOS an untrusted process gets an
        empty accessibility tree rather than an error, so a tool that just
        tried would report "no elements found" for a screen full of buttons
        and the user would go looking for the wrong bug.
        """
        return (False, f"not supported on {platform.system() or 'this platform'}")

    def info(self) -> dict[str, Any]:
        return {"adapter": self.name, "platform": platform.platform()}
