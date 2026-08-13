"""Approval prompts and the approver interface.

The broker never talks to a human directly. It raises ApprovalRequired
carrying a prompt, and the host application (chat UI, CLI, MCP client) is
responsible for showing that prompt and calling `approve()` if the user
consents. Keeping the broker I/O-free is what makes the whole layer testable
and what stops a "just auto-approve in this context" shortcut from being
added deep inside the decision code.

An Approver that answers without a human is a policy violation, not a
convenience. The only such implementation here is DenyingApprover, used for
background turns, which always says no.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Protocol

from jarvis.display import MAX_TAINT_SOURCES, shown
from jarvis.provenance import Approval, TaintSource
from jarvis.tiers import Origin, Tier


@dataclass(frozen=True)
class ApprovalPrompt:
    """Everything the user needs in order to answer well.

    The taint section is not decoration. When untrusted content is what put
    this action on the table, the user is the only component that can tell
    "the page asked for this" from "I asked for this", and they can only do
    that if the prompt says so.
    """

    tool: str
    args: dict
    args_digest: str
    tier: Tier
    origin: Origin
    turn_id: str
    reason: str
    taint: list[TaintSource] = field(default_factory=list)

    @property
    def summary(self) -> str:
        return f"{self.tool} requires approval ({self.reason})"

    def render(self) -> str:
        """The prompt as text. Every model-influenced string is escaped first.

        A terminal has no bidi isolation and no clipping, so `display.shown`
        is the whole defence here: without it a value containing `\\r` can
        overwrite the lines already printed and forge a different prompt, and
        a value containing `\\n` can add a row that reads like one the broker
        wrote. See display.py.
        """
        lines = [
            f"Approve {shown(self.tool)}?",
            f"  tier:   {self.tier.value}",
            f"  origin: {self.origin.value}",
        ]
        for key, value in self.args.items():
            lines.append(f"  {shown(str(key), 64)}: {shown(str(value))}")
        if self.taint:
            lines.append("")
            lines.append("  ⚠ This turn processed content the assistant did not author.")
            lines.append("    That content may be why this action is being proposed:")
            for source in self.taint[:MAX_TAINT_SOURCES]:
                lines.append(f"      - {shown(source.describe())} ({source.digest})")
            if len(self.taint) > MAX_TAINT_SOURCES:
                lines.append(f"      … and {len(self.taint) - MAX_TAINT_SOURCES} more")
        return "\n".join(lines)


class Approver(Protocol):
    def ask(self, prompt: ApprovalPrompt) -> bool: ...


class DenyingApprover:
    """Used whenever no user is present. Always refuses.

    Background turns get this, which is the mechanism behind "autonomy is off
    by default": a proactive trigger cannot approve its own confirm-tier work,
    so the only thing it can do with one is queue it.
    """

    def ask(self, prompt: ApprovalPrompt) -> bool:
        return False


def mint(prompt: ApprovalPrompt) -> Approval:
    """Create the approval token. Call only after a human said yes."""
    return Approval(
        turn_id=prompt.turn_id,
        tool=prompt.tool,
        args_digest=prompt.args_digest,
        granted_at=time.time(),
        prompt_shown=prompt.render(),
    )
