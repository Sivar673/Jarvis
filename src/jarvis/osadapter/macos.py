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

import subprocess
from typing import Any

from jarvis.osadapter.base import OSAdapter, Unsupported, WindowInfo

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

    def info(self) -> dict[str, Any]:
        base = super().info()
        base["adapter"] = self.name
        return base
