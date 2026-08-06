"""Kill switch.

`jarvis kill` writes a sentinel file. The broker stats it before every single
authorization, so already-running MCP servers stop granting immediately —
there is no process to signal and no daemon to restart. Revocation is
therefore not "ask the servers nicely to stop"; it is that the only code path
capable of minting a grant refuses to.

Fail-closed: if the sentinel's directory cannot be read, the switch reports
engaged. A permissions problem or an unmounted volume must not be a way to
re-enable tools.

The engaged state is deliberately sticky. Clearing it takes an explicit
`jarvis resume`, never a timeout and never an automatic retry, because every
plausible reason to hit the switch is a reason to look before resuming.
"""

from __future__ import annotations

import getpass
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class KillState:
    engaged: bool
    reason: str = ""
    since: float | None = None
    by: str = ""

    def describe(self) -> str:
        if not self.engaged:
            return "tools armed"
        when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.since or 0))
        return f"HALTED since {when} by {self.by or 'unknown'}: {self.reason or 'no reason given'}"


class KillSwitch:
    def __init__(self, path: Path):
        self.path = path

    def state(self) -> KillState:
        try:
            if not self.path.exists():
                return KillState(engaged=False)
            payload = json.loads(self.path.read_text() or "{}")
            return KillState(
                engaged=True,
                reason=payload.get("reason", ""),
                since=payload.get("since"),
                by=payload.get("by", ""),
            )
        except (json.JSONDecodeError, ValueError):
            # Sentinel present but unreadable: it exists, so we are halted.
            return KillState(engaged=True, reason="sentinel unparseable")
        except OSError as exc:
            return KillState(engaged=True, reason=f"sentinel unreadable ({exc.strerror})")

    @property
    def engaged(self) -> bool:
        return self.state().engaged

    def engage(self, reason: str = "") -> KillState:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "reason": reason,
            "since": time.time(),
            "by": _current_user(),
            "pid": os.getpid(),
        }
        self.path.write_text(json.dumps(payload, indent=2))
        return self.state()

    def release(self) -> KillState:
        self.path.unlink(missing_ok=True)
        return self.state()


def _current_user() -> str:
    try:
        return getpass.getuser()
    except (OSError, KeyError):
        return f"uid:{os.getuid()}"
