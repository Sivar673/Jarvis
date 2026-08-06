"""Permission tiers and call provenance.

Tier ordering matters: NEVER > CONFIRM > AUTO. When several rules match a
request the strictest one wins, so adding a rule can only ever tighten
policy, never loosen it. That property is what makes the deny list safe to
extend without re-auditing the whole config.
"""

from __future__ import annotations

import enum
import functools


@functools.total_ordering
class Tier(enum.Enum):
    AUTO = "auto"
    CONFIRM = "confirm"
    NEVER = "never"

    @property
    def strictness(self) -> int:
        return {"auto": 0, "confirm": 1, "never": 2}[self.value]

    def __lt__(self, other: "Tier") -> bool:
        return self.strictness < other.strictness

    @classmethod
    def strictest(cls, *tiers: "Tier") -> "Tier":
        return max(tiers, key=lambda t: t.strictness)


class Origin(enum.Enum):
    """Who caused this call to exist.

    USER_DIRECTED: the user asked for this action in this turn.
    INFERRED:      the assistant decided the action was a good idea.
    BACKGROUND:    a proactive trigger produced it with no user present.

    Origin is recorded on every audit line and it constrains approval:
    only USER_DIRECTED calls on an untainted turn may use a standing grant.
    """

    USER_DIRECTED = "user_directed"
    INFERRED = "inferred"
    BACKGROUND = "background"
