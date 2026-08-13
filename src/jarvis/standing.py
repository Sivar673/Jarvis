"""Standing grants, scoped to an attended session.

Without these, confirm tier means approving every single write by hand and
the layer gets switched off within a day. With them, the trust boundary needs
a precise statement of when they may be used — and that statement is the
whole point:

    A standing grant is consulted ONLY when the session that issued it is
    still attended, the calling turn belongs to that session, and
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

## Attendance, and why "session" is not "process"

Phase 1 said "session-scoped" and implemented process-scoped. The object
lived as long as the interpreter, and `find` merely *hid* grants from an
unattended turn rather than ending them. Two consequences:

  - A grant issued while you were at the keyboard was still live an hour
    later when you were not, waiting for the next attended-looking turn.
    Hiding is not revocation: attended → background → attended restored it.
  - "The session" had no representation at all, so a second session served
    by the same process inherited the first one's allowances.

Now attendance is a property of the session and it is a **one-way latch**.
`attach()` runs on every authorization. The moment it sees a turn with no
user present — or an attended gap longer than ATTENTION_IDLE_SECONDS — the
session is detached and every grant in it is destroyed, permanently. Coming
back to the keyboard does not restore them; it is a new session, and you
re-grant if you still want it. A grant therefore cannot survive into a turn
with no human present, in the strong sense: there is nothing left to survive.

The practical consequence is a deployment rule, not a bug: **background and
proactive work must run against its own StandingGrants instance.** Share one
with the interactive session and the first proactive tick destroys the user's
grants, which is safe but useless. A separate session for background work has
no grants in it by construction, which is the intended posture anyway.

Still deliberately in-memory. There is no file, so there is no stale
authority surviving a restart and nothing to steal off disk.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from pathlib import Path

import enum

from jarvis.device import UNKNOWN, Device, host
from jarvis.errors import Denied
from jarvis.paths import is_contained
from jarvis.tiers import Origin
from jarvis.provenance import TurnContext

class Authority(enum.Enum):
    """Who is asking for a standing grant.

    A standing grant converts every future instance of an action into no
    prompt at all. That is a policy change rather than an action, and the
    argument that a spoken confirmation token is deliberate enough to
    authorise *one* thing does not extend to authorising a class of things
    indefinitely — the person is not looking at a list of what they are
    about to stop being asked about.

    So the voice channel cannot create one. `VoiceApprovalGate` additionally
    holds no reference to `StandingGrants`, so this enum is the second of two
    independent reasons rather than the only one.
    """

    MANUAL = "manual"
    """A human at a keyboard, having read the scope."""

    VOICE = "voice"
    """Spoken. Refused for standing grants; fine for one-shot approvals."""


DEFAULT_TTL_SECONDS = 3600.0

ATTENTION_IDLE_SECONDS = 900.0
"""How long a session may go without an attended turn before it is detached.

Covers the case no per-turn check can: you walked away and nothing ran at
all, so no unattended turn ever arrived to trip the latch. Without this,
"attended" would mean "attended at some point in the last hour"."""


@dataclass(frozen=True)
class StandingGrant:
    tool: str
    session_id: str
    granted_at: float
    expires_at: float
    reason: str
    path_prefix: Path | None = None
    """When set, only calls whose resolved path sits under it match."""

    device: Device = UNKNOWN
    """Which machine the grant was issued at. Not spendable from another.

    A standing grant is the user saying "stop asking me about this while I am
    sitting here". The premise is presence, and presence is a property of a
    place. Phase 5's phone turn is a different place, so a grant made at the
    desk does not follow you out of the building — you re-grant if you still
    want it, having seen the scope again from wherever you now are."""

    def describe(self) -> str:
        scope = f" under {self.path_prefix}" if self.path_prefix else ""
        remaining = int(self.expires_at - time.time())
        return (f"{self.tool}{scope} at {self.device.describe()} "
                f"({remaining}s left) — {self.reason}")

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
    """One attended session's standing grants.

    The instance *is* the session. Its lifetime is the session's lifetime,
    and detaching it is irreversible — construct a new one for a new session.
    """

    def __init__(self, session_id: str | None = None, device: Device | None = None):
        self.session_id = session_id or uuid.uuid4().hex[:12]
        self.device = device or host()
        """The session's primary device — where it was started.

        Session identity is the pair. `member_id` is what a turn is stamped
        with, so a turn from another device is not a member of this session
        even when it carries the right session id, and the membership check
        that already existed does the device check for free.
        """
        self._grants: list[StandingGrant] = []
        self._attended = True
        self._last_attended = time.time()
        self._detached_reason = ""

    def member_id(self, device: Device) -> str:
        """Session identity as a turn sees it: session and device together."""
        return f"{self.session_id}@{device.id or 'unknown'}"

    @property
    def attended(self) -> bool:
        return self._attended

    @property
    def detached_reason(self) -> str:
        return self._detached_reason

    def attach(self, turn: TurnContext) -> str | None:
        """Observe a turn. Returns a reason string if this detached the session.

        Called by the broker on every authorization, before any path or tier
        check. It makes no allow/deny decision — the only thing it can do is
        destroy grants — so it is safe ahead of the checks and it must run on
        *every* call, including auto-tier reads, or an unattended turn that
        only reads would leave the latch untripped.
        """
        if not self._attended:
            return None

        if not turn.user_present:
            return self._detach("a turn ran with no user present")

        idle = time.time() - self._last_attended
        if idle > ATTENTION_IDLE_SECONDS:
            return self._detach(f"no attended turn for {int(idle)}s")

        self._last_attended = time.time()
        if turn.session_id is None:
            # Adopt. A turn arriving without a session joins the one already
            # running; it does not get to name a session of its own, so it
            # cannot claim membership of a session it was not part of.
            #
            # What it is stamped with is (session, device), so two devices in
            # one session hold two different memberships. That is the whole
            # device-scoping mechanism: it rides on the membership check that
            # was already here rather than adding a second gate beside it.
            turn.session_id = self.member_id(turn.device)
        return None

    def _detach(self, reason: str) -> str:
        count = len(self._grants)
        self._grants.clear()
        self._attended = False
        self._detached_reason = reason
        return f"{reason}; {count} standing grant(s) revoked"

    def end(self) -> str:
        """Explicitly end the session. Same latch, same irreversibility."""
        return self._detach("session ended") if self._attended else self._detached_reason

    def add(
        self,
        tool: str,
        *,
        reason: str,
        path_prefix: Path | None = None,
        ttl: float = DEFAULT_TTL_SECONDS,
        authority: Authority = Authority.MANUAL,
        device: Device | None = None,
    ) -> StandingGrant:
        """Create a standing grant.

        Call this only in response to an explicit user instruction such as
        "stop asking about writes under src for the next hour". It must never
        be called because the assistant judged the repetition annoying.

        Refused outright on a detached session, so a background turn cannot
        re-grant what its own arrival revoked, and refused outright for the
        voice channel — see `Authority`.
        """
        if authority is not Authority.MANUAL:
            raise Denied(
                f"a standing grant cannot be created by {authority.value}; "
                f"it is a policy change and needs a human at a keyboard who "
                f"can see the scope they are granting",
                rule="standing.authority",
            )
        if not self._attended:
            raise Denied(
                f"session {self.session_id} is no longer attended "
                f"({self._detached_reason}); standing grants need a human present",
                rule="standing.detached",
            )
        issued_at_device = device or self.device
        if not issued_at_device.known:
            raise Denied(
                "a standing grant must name the device it was issued at; the "
                "device is derived from the transport and this connection has "
                "none. See device.py.",
                rule="standing.device_unknown",
            )
        now = time.time()
        grant = StandingGrant(
            tool=tool,
            session_id=self.session_id,
            granted_at=now,
            expires_at=now + ttl,
            reason=reason,
            path_prefix=path_prefix.resolve() if path_prefix else None,
            device=issued_at_device,
        )
        self._grants.append(grant)
        return grant

    def find(
        self, tool: str, resolved_path: Path | None, turn: TurnContext, origin: Origin,
        args_tainted: bool,
    ) -> StandingGrant | None:
        """The gate. Returns None whenever fresh approval is required.

        Every condition is checked here rather than at the call site so that a
        future caller cannot reach standing grants without passing through it.

        Honesty about three of these lines: all three are currently
        **subsumed** and no test can distinguish them.

          `not self._attended`      `_detach` clears the grant list, so a
                                    detached session has nothing to return.
          `not turn.user_present`   `requires_fresh_approval` is False only
                                    when `user_present` is True.
          `not turn.device.known`   `add` refuses to issue a grant to an
                                    unknown device, so the per-grant device
                                    comparison below already skips every
                                    grant for a device-less turn. Added in
                                    Phase 4 Step 3 and found subsumed by
                                    mutation the same day.

        Deleting any of them leaves the suite green — verified by mutation,
        not assumed.

        They stay because each is load-bearing under a plausible future edit
        (a `_detach` that stops clearing, a predicate that stops consulting
        presence, an `add` that stops requiring a device), and because a gate
        that is cheap and unreachable is a better failure mode here than one
        that is missing. What they are not is *tested*, and the README says so
        rather than counting them as evidence.
        """
        if not self._attended:
            return None
        if not turn.user_present:
            return None
        if not turn.device.known:
            # A turn whose device was never established. Checked before the
            # membership comparison so the refusal names the real reason
            # rather than "session mismatch".
            return None
        if turn.session_id != self.member_id(turn.device):
            # Includes session_id None: a turn nobody adopted holds no
            # membership, and membership is what a standing grant is scoped
            # to. Since membership is (session, device), a phone turn in this
            # session fails here — it holds a different membership, not a
            # missing one.
            return None
        if turn.requires_fresh_approval(origin, args_tainted):
            return None
        for grant in self._grants:
            if grant.device.id != turn.device.id:
                # Belt to the membership braces above. That check already
                # excludes a foreign device from the session, so this can only
                # fire if a future edit lets a session span devices — which is
                # a plausible edit, and the grant is the thing that must stay
                # device-scoped whatever the session does.
                continue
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
