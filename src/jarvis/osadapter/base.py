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

    def info(self) -> dict[str, Any]:
        return {"adapter": self.name, "platform": platform.platform()}
