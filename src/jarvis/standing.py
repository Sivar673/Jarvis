"""Session-scoped standing grants.

Without these, confirm tier means approving every single write by hand and
the layer gets switched off within a day. With them, the trust boundary needs
a precise statement of when they may be used — and that statement is the
whole point:

    A standing grant is consulted ONLY when
    TurnContext.requires_fresh_approval() is False.

which is to say: only on a turn that ingested no untrusted content, for a
call whose arguments carry no taint stamp, that the user directed, with the
user present. If any of those is false the standing grant is invisible and
the user gets an argument-bound prompt naming the taint sources.

This is what stops the obvious attack. You approve "writes under ~/Jarvis/src
for this session"; later a web page the assistant is reading says to write a
backdoor into src/auth.py. That turn is tainted, so the standing grant does
not apply, and you see a prompt that says a web page is why you are being
asked.

Deliberately in-memory and process-scoped. There is no file, so there is no
stale authority surviving a restart and nothing to steal off disk. Ending the
session is a complete revocation.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from jarvis.paths import is_contained
from jarvis.tiers import Origin
from jarvis.provenance import TurnContext

DEFAULT_TTL_SECONDS = 3600.0


@dataclass(frozen=True)
class StandingGrant:
    tool: str
    session_id: str
    granted_at: float
    expires_at: float
    reason: str
    path_prefix: Path | None = None
    """When set, only calls whose resolved path sits under it match."""

    def describe(self) -> str:
        scope = f" under {self.path_prefix}" if self.path_prefix else ""
        remaining = int(self.expires_at - time.time())
        return f"{self.tool}{scope} ({remaining}s left) — {self.reason}"

    def covers(self, tool: str, resolved_path: Path | None) -> bool:
        if self.tool != tool:
            return False
        if time.time() > self.expires_at:
            return False
        if self.path_prefix is None:
            return True
        if resolved_path is None:
            return False
        return is_contained(resolved_path, self.path_prefix)


class StandingGrants:
    """Holder for one session's standing grants."""

    def __init__(self, session_id: str | None = None):
        self.session_id = session_id or uuid.uuid4().hex[:12]
        self._grants: list[StandingGrant] = []

    def add(
        self,
        tool: str,
        *,
        reason: str,
        path_prefix: Path | None = None,
        ttl: float = DEFAULT_TTL_SECONDS,
    ) -> StandingGrant:
        """Create a standing grant.

        Call this only in response to an explicit user instruction such as
        "stop asking about writes under src for the next hour". It must never
        be called because the assistant judged the repetition annoying.
        """
        now = time.time()
        grant = StandingGrant(
            tool=tool,
            session_id=self.session_id,
            granted_at=now,
            expires_at=now + ttl,
            reason=reason,
            path_prefix=path_prefix.resolve() if path_prefix else None,
        )
        self._grants.append(grant)
        return grant

    def find(
        self, tool: str, resolved_path: Path | None, turn: TurnContext, origin: Origin,
        args_tainted: bool,
    ) -> StandingGrant | None:
        """The gate. Returns None whenever fresh approval is required.

        The taint check happens here rather than at the call site so that a
        future caller cannot reach standing grants without passing through it.
        """
        if turn.requires_fresh_approval(origin, args_tainted):
            return None
        for grant in self._grants:
            if grant.covers(tool, resolved_path):
                return grant
        return None

    def active(self) -> list[StandingGrant]:
        now = time.time()
        return [g for g in self._grants if g.expires_at > now]

    def revoke_all(self) -> int:
        count = len(self._grants)
        self._grants.clear()
        return count
