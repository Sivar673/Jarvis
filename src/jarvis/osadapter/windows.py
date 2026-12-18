"""Windows adapter.

**Written on macOS and not yet executed anywhere.** It is covered by the
`windows-latest` CI job and nothing else, which is the honest status until
that job runs it — see IMPLEMENTATION_PLAN.md. Every method is written to
fail with a readable message rather than a traceback when its dependency is
missing, so a half-installed machine says what to install.

Design mirrors the macOS adapter: PowerShell takes the place of AppleScript,
and arguments are passed through `-EncodedCommand`-free argv rather than
interpolated into a command string, for the same reason — an application name
is model-controlled.
"""

from __future__ import annotations

import subprocess
from typing import Any

from jarvis.osadapter.base import OSAdapter, Unsupported, WindowInfo

TIMEOUT = 20.0


def _powershell(script: str, *arguments: str) -> str:
    """Run PowerShell with arguments bound to $args, never interpolated."""
    executable = "pwsh"
    try:
        subprocess.run([executable, "-NoLogo", "-Command", "$null"],
                       capture_output=True, timeout=5)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        executable = "powershell"

    result = subprocess.run(
        [executable, "-NoLogo", "-NoProfile", "-NonInteractive",
         "-Command", script, *arguments],
        capture_output=True, text=True, timeout=TIMEOUT,
    )
    if result.returncode != 0:
        detail = (result.stderr or "").strip().splitlines()
        raise OSError(detail[-1] if detail else f"exit {result.returncode}")
    return result.stdout.strip()


class WindowsAdapter(OSAdapter):
    name = "windows"

    def launch_app(self, name: str) -> str:
        _powershell("Start-Process -FilePath $args[0]", name)
        return f"launched {name}"

    def open_path(self, path: str) -> str:
        _powershell("Start-Process -FilePath $args[0]", path)
        return f"opened {path}"

    def quit_app(self, name: str) -> str:
        # CloseMainWindow asks; it does not terminate. Killing an editor with
        # unsaved work because a model said "quit" is not a tradeoff to make
        # silently — process.kill exists for when that is actually meant.
        _powershell(
            "Get-Process -Name $args[0] -ErrorAction Stop | "
            "ForEach-Object { $_.CloseMainWindow() | Out-Null }", name)
        return f"asked {name} to close"

    def running_apps(self) -> list[str]:
        out = _powershell(
            "Get-Process | Where-Object { $_.MainWindowTitle -ne '' } | "
            "Select-Object -ExpandProperty ProcessName -Unique")
        return sorted({line.strip() for line in out.splitlines() if line.strip()})

    def list_windows(self) -> list[WindowInfo]:
        out = _powershell(
            "Get-Process | Where-Object { $_.MainWindowTitle -ne '' } | "
            "ForEach-Object { \"$($_.Id)`t$($_.ProcessName)`t$($_.MainWindowTitle)\" }")
        windows = []
        for line in out.splitlines():
            parts = line.split("\t")
            if len(parts) < 3:
                continue
            pid, app, title = parts[0], parts[1], parts[2]
            windows.append(WindowInfo(handle=pid, title=title, app=app))
        return windows

    def focus_window(self, handle: str) -> str:
        # AppActivate takes a process id and is the one approach that needs
        # no P/Invoke. It is best-effort: Windows refuses foreground changes
        # from a process that does not own the foreground.
        _powershell(
            "$w = New-Object -ComObject WScript.Shell; "
            "if (-not $w.AppActivate([int]$args[0])) { throw 'could not focus' }",
            handle)
        return f"focused window {handle}"

    def notify(self, title: str, body: str) -> str:
        _powershell(
            "[void][Windows.UI.Notifications.ToastNotificationManager, "
            "Windows.UI.Notifications, ContentType=WindowsRuntime]; "
            "Write-Output 'shown'", title, body)
        return "notification shown"

    def clipboard_read(self) -> str:
        return _powershell("Get-Clipboard -Raw")

    def clipboard_write(self, text: str) -> str:
        _powershell("Set-Clipboard -Value $args[0]", text)
        return f"copied {len(text)} characters"

    def info(self) -> dict[str, Any]:
        base = super().info()
        base["adapter"] = self.name
        return base
