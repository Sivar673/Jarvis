"""Drafted actions from the proactive loop.

Autonomy is off by default: a background trigger may compose an action and
put it here, but promotion to execution is a user act. Structurally this
holds because a background TurnContext has `user_present=False`, so
`Broker.approve` refuses to record an approval on it and `authorize` never
reaches a grant for confirm-tier work. The queue is where those blocked
actions land instead of being dropped.

Promotion deliberately does not carry the original approval forward. The user
promotes an item in a *new* foreground turn, and that turn re-runs the full
authorize path — including the taint warning, since the drafting turn's taint
sources travel with the item.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from jarvis.provenance import Channel, TaintSource, TurnContext
from jarvis.tiers import Origin


@dataclass
class QueuedAction:
    tool: str
    args: dict[str, Any]
    rationale: str
    """Why the loop thought this was worth doing. Shown at promotion time."""

    drafted_at: float = field(default_factory=time.time)
    action_id: str = field(default_factory=lambda: uuid.uuid4().hex[:10])
    origin: str = Origin.BACKGROUND.value
    taint_sources: list[str] = field(default_factory=list)
    status: str = "queued"

    def describe(self) -> str:
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(self.drafted_at))
        head = f"[{self.action_id}] {self.tool}  (drafted {when})"
        body = [f"    {k}: {v}" for k, v in self.args.items()]
        body.append(f"    why: {self.rationale}")
        if self.taint_sources:
            body.append("    ⚠ drafted from untrusted content:")
            body.extend(f"        - {s}" for s in self.taint_sources)
        return "\n".join([head, *body])


class ActionQueue:
    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def draft(self, action: QueuedAction, turn: TurnContext | None = None) -> QueuedAction:
        if turn is not None:
            action.taint_sources = [s.describe() for s in turn.taint]
        fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, (json.dumps(asdict(action), default=str) + "\n").encode())
            os.fsync(fd)
        finally:
            os.close(fd)
        return action

    def pending(self) -> list[QueuedAction]:
        if not self.path.exists():
            return []
        latest: dict[str, QueuedAction] = {}
        with self.path.open() as handle:
            for line in handle:
                if not line.strip():
                    continue
                try:
                    latest_action = QueuedAction(**json.loads(line))
                except (json.JSONDecodeError, TypeError):
                    continue
                latest[latest_action.action_id] = latest_action
        return [a for a in latest.values() if a.status == "queued"]

    def get(self, action_id: str) -> QueuedAction | None:
        for action in self.pending():
            if action.action_id == action_id:
                return action
        return None

    def resolve(self, action_id: str, status: str) -> QueuedAction | None:
        """Mark an item promoted or discarded by appending a new revision.

        The file stays append-only, matching the audit log, so the history of
        what was drafted and never run is preserved.
        """
        action = self.get(action_id)
        if action is None:
            return None
        action.status = status
        fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, (json.dumps(asdict(action), default=str) + "\n").encode())
            os.fsync(fd)
        finally:
            os.close(fd)
        return action

    def rehydrate_taint(self, action: QueuedAction, turn: TurnContext) -> None:
        """Carry the drafting turn's taint into the promoting turn.

        Without this, promotion would look like a clean user-directed action
        and skip the taint warning — laundering exactly the influence the
        boundary exists to surface.
        """
        for described in action.taint_sources:
            channel, _, locator = described.partition(":")
            try:
                parsed = Channel(channel)
            except ValueError:
                parsed = Channel.TOOL_RESULT
            turn.taint.append(
                TaintSource(channel=parsed, locator=locator, digest="from-queue")
            )
