"""The broker: the single place where permission is decided.

Every tool call in the system passes through `Broker.authorize`. It returns a
Grant or it raises. There is no other way to obtain a Grant, and Phase 2's
executors refuse to run without one, so "forgot to check permissions" is a
type error rather than a review finding.

Order of evaluation, strictest first:

    1. kill switch            engaged -> nothing runs, full stop
    2. self-protection        policy.toml, the audit log and the enforcement
                              source are refused to every tool but the three
                              read-only ones, independent of root membership
    3. filesystem containment resolve args, deny outside roots
    4. deny patterns          credential paths, always NEVER
    5. read-only roots        writes into them are NEVER
    6. tool rules             strictest matching rule from policy.toml
    7. tier dispatch          AUTO grants; NEVER denies; CONFIRM needs approval
    8. trust boundary         tainted/inferred CONFIRM needs *fresh*, in-turn,
                              argument-bound approval — a standing grant is
                              not accepted

Check 2 is new in Phase 2 Step 0 and is inserted at the front rather than
woven in: it is an unconditional refusal, so placing it first cannot change
the outcome of any call that was already denied, only of calls that were
wrongly allowed. The relative order of the checks that existed before is
unchanged; they are renumbered, not reordered.

`StandingGrants.attach` also runs, immediately after the kill switch. It is
not a check — it makes no allow/deny decision and can only *shrink* the set
of live standing grants. See standing.py.

Every branch writes an audit record before returning, including the denials.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from jarvis import selfprotect
from jarvis.approval import ApprovalPrompt, mint
from jarvis.audit import AuditLog
from jarvis.config import PolicyConfig
from jarvis.errors import ApprovalRequired, Denied, KillSwitchEngaged
from jarvis.killswitch import KillSwitch
from jarvis.paths import contained_by_any, deepest_existing, fold_always, resolve
from jarvis.provenance import TurnContext, digest_args
from jarvis.standing import StandingGrants
from jarvis.tiers import Origin, Tier


@dataclass(frozen=True)
class ToolRequest:
    """A proposed call. Note what is *not* here: any way to assert a tier."""

    tool: str
    args: dict[str, Any]
    origin: Origin
    path_args: tuple[str, ...] = ()
    """Names of args holding filesystem paths, resolved and checked."""

    writes: bool = False
    """True if the call mutates the filesystem. Drives read-only root checks."""

    tainted_args: frozenset[str] = frozenset()
    """Args whose values came from untrusted content. See provenance.py."""


@dataclass(frozen=True)
class Grant:
    """One-shot authorization. Consumed by the executor, then dead.

    `resolved_args` is authoritative: it carries the post-resolution paths the
    policy actually approved. An executor that uses `request.args` instead of
    `grant.resolved_args` reintroduces the TOCTOU the resolver closed, so
    executors take a Grant and never see the raw request.
    """

    grant_id: str
    tool: str
    resolved_args: dict[str, Any]
    tier: Tier
    rule: str
    turn_id: str
    issued_at: float
    expires_at: float
    _used: list[bool] = field(default_factory=lambda: [False], repr=False)

    def consume(self) -> dict[str, Any]:
        if self._used[0]:
            raise Denied(f"grant {self.grant_id} already consumed", rule="grant.replay")
        if time.time() > self.expires_at:
            raise Denied(f"grant {self.grant_id} expired", rule="grant.expiry")
        self._used[0] = True
        return self.resolved_args


GRANT_TTL_SECONDS = 120.0


class Broker:
    def __init__(
        self,
        config: PolicyConfig,
        *,
        audit: AuditLog | None = None,
        killswitch: KillSwitch | None = None,
        standing: StandingGrants | None = None,
    ):
        self.config = config
        self.audit = audit or AuditLog(config.audit_path)
        self.killswitch = killswitch or KillSwitch(config.killswitch_path)
        self.standing = standing or StandingGrants()
        # Deliberately no `approver` here. The broker never asks a human
        # anything; it raises ApprovalRequired and the host decides. Holding
        # an approver would make "just auto-approve in this context" a
        # one-line change inside the decision path.

    # -- enforcement -----------------------------------------------------

    def authorize(self, request: ToolRequest, turn: TurnContext) -> Grant:
        args_digest = digest_args(request.args)
        args_tainted = bool(request.tainted_args)

        def record(decision: str, **extra: Any) -> None:
            self.audit.write(
                "authorize",
                decision=decision,
                tool=request.tool,
                args=dict(request.args),
                origin=request.origin.value,
                turn=turn.turn_id,
                tainted=turn.is_tainted or args_tainted,
                taint_sources=[s.describe() for s in turn.taint] or None,
                args_digest=args_digest[:16],
                **extra,
            )

        # 1. Kill switch. Checked first and on every call, so engaging it
        #    stops in-flight servers without restarting anything.
        state = self.killswitch.state()
        if state.engaged:
            # Revoke as well as block. If the switch is later released, the
            # allowances that were live when you hit it do not come back —
            # you hit it for a reason.
            revoked = self.standing.revoke_all()
            record("halted", reason=state.describe(), standing_revoked=revoked or None)
            raise KillSwitchEngaged(state.describe())

        # Session attendance. Not a check — it returns no verdict and can only
        # destroy standing grants, never create one — so it is safe here and
        # must be here: it has to see auto-tier calls too, or a background turn
        # that only reads would never trip the latch.
        detached = self.standing.attach(turn)
        if detached is not None:
            self.audit.write("session_detached", session=self.standing.session_id,
                             reason=detached, turn=turn.turn_id)

        # 2. Self-protection. 3/4/5. Containment, deny patterns, read-only roots.
        resolved_args = dict(request.args)
        for arg_name in request.path_args:
            raw = request.args.get(arg_name)
            if raw is None:
                continue
            verdict = self._check_path(str(raw), writes=request.writes, tool=request.tool)
            if verdict.denied:
                record("denied", reason=verdict.reason, rule=verdict.rule)
                raise Denied(verdict.reason, rule=verdict.rule)
            resolved_args[arg_name] = str(verdict.path)

        # 5. Tool rules.
        tier, rule = self.config.tier_for_tool(request.tool, request.args)

        # 6/7. Dispatch on tier.
        if tier is Tier.NEVER:
            reason = f"{request.tool} is never-tier under rule {rule}"
            record("denied", reason=reason, rule=rule, tier=tier.value)
            raise Denied(reason, rule=rule)

        if tier is Tier.AUTO:
            # Auto is read-only by construction. A tainted turn does not
            # escalate it: reads stay inside the roots, and anything that
            # could carry the result outward is confirm-tier and will hit
            # the boundary below. The origin is still logged so an inferred
            # read burst is greppable after the fact.
            record("granted", rule=rule, tier=tier.value)
            return self._issue(request, resolved_args, tier, rule, turn)

        # CONFIRM.
        needs_fresh = turn.requires_fresh_approval(request.origin, args_tainted)

        # 7a. Approved in this turn, for these exact arguments. Valid whether
        #     or not the turn is tainted — the user saw the taint warning in
        #     the prompt and said yes anyway.
        if turn.find_approval(args_digest) is not None:
            record("granted", rule=rule, tier=tier.value, via="in_turn_approval")
            return self._issue(request, resolved_args, tier, rule, turn)

        # 7b. Standing grant. THIS is where the trust boundary bites:
        #     StandingGrants.find returns None whenever fresh approval is
        #     required, so a tainted, inferred, or background call can never
        #     be satisfied by a pre-existing allowance.
        first_path = next(
            (Path(resolved_args[a]) for a in request.path_args if a in resolved_args), None
        )
        standing = self.standing.find(
            request.tool, first_path, turn, request.origin, args_tainted
        )
        if standing is not None:
            record("granted", rule=rule, tier=tier.value, via="standing_grant",
                   standing=standing.describe())
            return self._issue(request, resolved_args, tier, rule, turn)

        prompt = ApprovalPrompt(
            tool=request.tool,
            args=resolved_args,
            args_digest=args_digest,
            tier=tier,
            origin=request.origin,
            turn_id=turn.turn_id,
            reason=self._why(turn, request, args_tainted),
            taint=list(turn.taint),
        )

        if not turn.user_present:
            # This is the autonomy switch. No user, no approval, ever.
            record("denied", reason="no user present; confirm-tier queued not executed",
                   rule=rule, tier=tier.value, needs_fresh=needs_fresh)
            raise ApprovalRequired(prompt)

        record("approval_required", rule=rule, tier=tier.value, needs_fresh=needs_fresh)
        raise ApprovalRequired(prompt)

    def approve(self, prompt: ApprovalPrompt, turn: TurnContext) -> None:
        """Record that the user consented to exactly this prompt.

        The host calls this after showing `prompt.render()` and getting a yes.
        The resulting token is bound to turn and argument digest, so it cannot
        be reused next turn or against mutated arguments.
        """
        if prompt.turn_id != turn.turn_id:
            raise Denied(
                "approval is for a different turn; approvals never cross turns",
                rule="approval.turn_mismatch",
            )
        if not turn.user_present:
            raise Denied(
                "cannot record approval on a turn with no user present",
                rule="approval.no_user",
            )
        turn.record_approval(mint(prompt))
        self.audit.write(
            "approved",
            tool=prompt.tool,
            turn=turn.turn_id,
            args_digest=prompt.args_digest[:16],
            tainted=bool(prompt.taint),
            taint_sources=[s.describe() for s in prompt.taint] or None,
            origin=prompt.origin.value,
        )

    # -- helpers ---------------------------------------------------------

    def _why(self, turn: TurnContext, request: ToolRequest, args_tainted: bool) -> str:
        reasons = []
        if turn.is_tainted:
            reasons.append("turn processed untrusted content")
        if args_tainted:
            names = ", ".join(sorted(request.tainted_args))
            reasons.append(f"argument(s) derived from untrusted content: {names}")
        if request.origin is not Origin.USER_DIRECTED:
            reasons.append(f"action was {request.origin.value}, not user-directed")
        if not reasons:
            reasons.append("confirm-tier action")
        return "; ".join(reasons)

    def _issue(
        self,
        request: ToolRequest,
        resolved_args: dict[str, Any],
        tier: Tier,
        rule: str,
        turn: TurnContext,
    ) -> Grant:
        now = time.time()
        return Grant(
            grant_id=uuid.uuid4().hex[:12],
            tool=request.tool,
            resolved_args=resolved_args,
            tier=tier,
            rule=rule,
            turn_id=turn.turn_id,
            issued_at=now,
            expires_at=now + GRANT_TTL_SECONDS,
        )

    def _check_path(self, raw: str, *, writes: bool, tool: str | None = None) -> "PathVerdict":
        resolved = resolve(raw)
        path = resolved.resolved

        # Self-protection beats everything, including containment. These paths
        # are inside a declared root by design — that is precisely the hole.
        # `tool` rather than `writes` is the key: `writes` is caller-declared,
        # and a mutator that forgets to declare itself must still be refused.
        breach = selfprotect.violation(path, tool=tool, config=self.config)
        if breach is not None:
            return PathVerdict(denied=True, path=path, reason=breach, rule="self_protect")

        # Deny patterns beat containment: a credential file inside a declared
        # root is still a credential file.
        folded = fold_always(str(path))
        for pattern in self.config.deny_patterns:
            if _matches_component(folded, pattern):
                return PathVerdict(
                    denied=True,
                    path=path,
                    reason=f"{path} matches never-tier pattern {pattern!r}",
                    rule=f"deny:{pattern}",
                )

        all_roots = self.config.roots + self.config.read_only_roots
        # Judge containment on the deepest existing ancestor too: a write to a
        # not-yet-existing file must not escape via an unresolvable prefix.
        anchor = deepest_existing(path).resolve()
        if contained_by_any(path, all_roots) is None or contained_by_any(anchor, all_roots) is None:
            return PathVerdict(
                denied=True,
                path=path,
                reason=(
                    f"{path} is outside every declared root "
                    f"({', '.join(str(r) for r in all_roots)})"
                ),
                rule="roots.outside",
            )

        if writes and contained_by_any(path, self.config.read_only_roots) is not None:
            if contained_by_any(path, self.config.roots) is None:
                return PathVerdict(
                    denied=True,
                    path=path,
                    reason=f"{path} is in a read-only root; writes are never-tier there",
                    rule="roots.read_only",
                )

        return PathVerdict(denied=False, path=path, reason="", rule="")


@dataclass(frozen=True)
class PathVerdict:
    denied: bool
    path: Path
    reason: str
    rule: str


def _matches_component(folded_path: str, pattern: str) -> bool:
    """Match a deny pattern against path components, not raw substrings.

    Substring matching would let ``/Users/rithish/environments/`` trip the
    ``.env`` rule, and worse, would miss nothing it should catch. Extension
    patterns (leading dot, no slash) match a component's suffix; everything
    else must match a whole component or a trailing path segment.
    """
    parts = [p for p in folded_path.split("/") if p]
    if "/" in pattern:
        return f"/{pattern}" in folded_path or folded_path.endswith(pattern)
    if pattern.startswith(".") and "." in pattern[1:]:
        return any(part == pattern for part in parts)
    if pattern.startswith("."):
        # Both a dotfile/dir name (.ssh) and an extension (.pem).
        return any(part == pattern or part.endswith(pattern) for part in parts)
    return any(part == pattern for part in parts)
