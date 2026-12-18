"""The broker: the single place where permission is decided.

Every tool call in the system passes through `Broker.authorize`. It returns a
Grant or it raises. There is no other way to obtain a Grant, and Phase 2's
executors refuse to run without one, so "forgot to check permissions" is a
type error rather than a review finding.

Order of evaluation, strictest first:

    1. kill switch            engaged -> nothing runs, full stop
    2. resolution             every argument must already be a value; anything
                              that would resolve after the prompt is built is
                              a hard error, and declared globs are expanded
                              here so the expansion is what gets approved
    3. self-protection        policy.toml, the audit log and the enforcement
                              source are refused to every tool but the three
                              read-only ones, independent of root membership
    4. filesystem containment resolve args, deny outside roots
    5. deny patterns          credential paths, always NEVER
    6. read-only roots        writes into them are NEVER
    7. tool rules             strictest matching rule from policy.toml
    8. tier dispatch          AUTO grants; NEVER denies; CONFIRM needs approval
    9. trust boundary         tainted/inferred CONFIRM needs *fresh*, in-turn,
                              argument-bound approval — a standing grant is
                              not accepted

Check 3 is from Phase 2 Step 0 and check 2 from Phase 4 Step 1; both are
inserted at the front rather than woven in. Each is an unconditional refusal,
so placing it early cannot change the outcome of any call that was already
denied, only of calls that were wrongly allowed. The relative order of the
checks that existed before is unchanged; they are renumbered, not reordered.

One thing check 2 also moved: the digest an approval binds is now taken over
the arguments *after* resolution and expansion, not before. See resolution.py.

`StandingGrants.attach` also runs, immediately after the kill switch. It is
not a check — it makes no allow/deny decision and can only *shrink* the set
of live standing grants. See standing.py.

Every branch writes an audit record before returning, including the denials.
"""

from __future__ import annotations

import hashlib
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from jarvis import selfprotect
from jarvis.approval import ApprovalPrompt, mint
from jarvis.audit import AuditLog
from jarvis.chain import ProvenanceChain
from jarvis.config import PolicyConfig
from jarvis.device import Device
from jarvis.errors import ApprovalRequired, Denied, KillSwitchEngaged
from jarvis.killswitch import KillSwitch
from jarvis.paths import (
    ResolvedPath,
    contained_by_any,
    deepest_existing,
    fold_always,
    resolve,
)
from jarvis.provenance import TurnContext
from jarvis.resolution import LateResolution, digest, freeze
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

    redact_args: tuple[str, ...] = ()
    """Names of args whose *values* must not reach the audit log.

    Declared by the tool spec, not guessed from the key name. `audit._redact`
    already masks anything called `password` or `token`, which covers the
    arguments that announce themselves; this covers the ones that do not.

    There is currently one: `gui.type_text`'s payload. Synthetic typing is the
    only tool whose argument is by definition "whatever is about to be entered
    into a field", and Jarvis cannot know whether that field is a search box
    or a password prompt. Logging it verbatim would make ~/Jarvis/audit.jsonl
    a transcript of every keystroke Jarvis ever sent.

    What is logged instead is the length and a digest, so "what did it type?"
    is still answerable against a candidate string — you can prove the log
    matches a value you already hold, without the log holding it for you. The
    user still sees the full text in the approval prompt, which is where
    content is meant to be checked. See audit.py and servers/control.py.
    """

    glob_args: tuple[str, ...] = ()
    """Names of args holding patterns that expand to a set of paths.

    Expanded by the broker *before* the prompt is built, and the expansion is
    what enters `resolved_args`, the digest and the prompt. See resolution.py:
    an argument that expands after the user has answered is an argument the
    user did not approve."""


def _mask(args: dict[str, Any], redact: tuple[str, ...]) -> dict[str, Any]:
    """Replace declared-secret values with their length and digest.

    Not deletion: an absent key reads as "the tool was called without it",
    which is a different and misleading fact. A masked key says the argument
    was there, how big it was, and lets anyone holding a candidate value
    prove it was the one used.
    """
    if not redact:
        return args
    masked = dict(args)
    for key in redact:
        if key not in masked:
            continue
        raw = masked[key]
        text = raw if isinstance(raw, str) else str(raw)
        fingerprint = hashlib.sha256(text.encode()).hexdigest()[:16]
        masked[key] = f"<{len(text)} chars, sha256:{fingerprint}>"
    return masked


_MINT = object()
"""Held by this module. `Grant.__post_init__` refuses to construct without it.

This does not make forgery impossible — nothing in Python does — but it moves
the cost from "a Grant is a dataclass, I'll just make one" to "I deliberately
imported a private sentinel from the broker". Reviewers can grep for `_MINT`
and find every construction site; there is currently one.
"""


@dataclass(frozen=True)
class Grant:
    """One-shot authorization. Consumed by the executor, then dead.

    `resolved_args` is authoritative: it carries the post-resolution paths the
    policy actually approved. An executor that uses `request.args` instead of
    `grant.resolved_args` reintroduces the TOCTOU the resolver closed, so
    executors take a Grant and never see the raw request.

    `path_facts` carries what the resolver *learned* alongside what it decided.
    The executor needs `ResolvedPath.tail_exists` to pick its open flags — a
    path whose final component did not exist at check time must be created
    with O_EXCL, or the check's conclusion is silently untrue by the time the
    syscall runs. Recomputing that in the executor would reintroduce the race,
    so it travels on the grant instead. See servers/safeio.py.
    """

    grant_id: str
    tool: str
    resolved_args: dict[str, Any]
    tier: Tier
    rule: str
    turn_id: str
    issued_at: float
    expires_at: float
    path_facts: dict[str, ResolvedPath] = field(default_factory=dict)
    expansions: dict[str, tuple[str, ...]] = field(default_factory=dict)
    """What each declared glob argument expanded to, at check time.

    Read through `expansion()`, never off `resolved_args` directly, so an
    executor asking about an argument nobody declared gets a refusal instead
    of a pattern it would then expand itself."""

    via: str = ""
    """How authorization was reached: auto, in_turn_approval, standing_grant.

    Recorded on the grant as well as in the audit log so the service can
    report it without re-deriving it. A client that sees `standing_grant`
    knows no human was asked for *this* call."""

    _used: list[bool] = field(default_factory=lambda: [False], repr=False)
    _mint: Any = None

    def __post_init__(self) -> None:
        if self._mint is not _MINT:
            raise Denied(
                "Grant is not constructible outside Broker.authorize",
                rule="grant.forged",
            )

    def consume(self) -> dict[str, Any]:
        if self._used[0]:
            raise Denied(f"grant {self.grant_id} already consumed", rule="grant.replay")
        if time.time() > self.expires_at:
            raise Denied(f"grant {self.grant_id} expired", rule="grant.expiry")
        self._used[0] = True
        return self.resolved_args

    def facts(self, arg_name: str) -> ResolvedPath:
        """The resolver's findings for a path argument.

        Raises rather than defaulting: an executor asking about an argument
        the broker never resolved is a wiring bug, and guessing `tail_exists`
        would guess the unsafe way.
        """
        if arg_name not in self.path_facts:
            raise Denied(
                f"{self.tool}: no resolved path recorded for {arg_name!r}; "
                f"the tool spec must declare it in path_args",
                rule="grant.unresolved_path",
            )
        return self.path_facts[arg_name]

    def expansion(self, arg_name: str) -> tuple[str, ...]:
        """The file set a glob argument was approved for.

        Raises for an argument the broker never expanded, for the same reason
        `facts()` does: an executor that falls back to expanding the pattern
        itself would be acting on whatever the directory holds now, not on
        what the user saw. See resolution.py.
        """
        if arg_name not in self.expansions:
            raise Denied(
                f"{self.tool}: {arg_name!r} was not expanded at authorization; "
                f"the tool spec must declare it in glob_args. Expanding it here "
                f"would act on a different file set than the one approved.",
                rule="grant.unexpanded_glob",
            )
        return self.expansions[arg_name]


GRANT_TTL_SECONDS = 120.0


class Broker:
    def __init__(
        self,
        config: PolicyConfig,
        *,
        audit: AuditLog | None = None,
        killswitch: KillSwitch | None = None,
        standing: StandingGrants | None = None,
        on_session_detached: Any = None,
    ):
        self.config = config
        self.audit = audit or AuditLog(config.audit_path)
        self.chain = ProvenanceChain(self.audit)
        self.killswitch = killswitch or KillSwitch(config.killswitch_path)
        self.standing = standing or StandingGrants()
        self.on_session_detached = on_session_detached
        """Called with the detach reason when the attendance latch trips.

        The broker does not know what else is session-scoped — working memory
        is, and Phase 5 will add more — so it announces rather than reaches.
        A callback and not an event, because this has to run inside the same
        call that detached: anything session-scoped must be gone before the
        next authorization is decided, not shortly afterwards."""

        # Deliberately no `approver` here. The broker never asks a human
        # anything; it raises ApprovalRequired and the host decides. Holding
        # an approver would make "just auto-approve in this context" a
        # one-line change inside the decision path.

    # -- enforcement -----------------------------------------------------

    def authorize(self, request: ToolRequest, turn: TurnContext) -> Grant:
        # Freeze before anything else looks at the arguments. Every later step
        # — the digest, the containment check, the prompt, the grant — reads
        # `frozen`, so there is one object in play and no opportunity for the
        # caller's dict to say something different afterwards. `late` is held
        # rather than raised so the kill switch still gets to answer first;
        # halting is stricter than refusing.
        try:
            frozen = freeze(request.args)
            late: LateResolution | None = None
        except LateResolution as exc:
            frozen, late = {}, exc

        args_digest = digest(frozen) if late is None else ""
        args_tainted = bool(request.tainted_args)

        if turn.recorder is None:
            # The broker owns the audit log, so it is the component that can
            # make a turn's ingestions addressable. Attaching here as well as
            # in `TurnRegistry.begin` covers the in-process path, where a
            # `TurnContext` is constructed by whoever felt like it and would
            # otherwise ingest without leaving an anchor. Attaching cannot
            # change any decision — it only causes an extra log line — so it
            # is safe ahead of the checks.
            turn.recorder = self.chain.recorder

        def record(decision: str, **extra: Any) -> None:
            self.audit.write(
                "authorize",
                decision=decision,
                tool=request.tool,
                # The frozen form, not the caller's. If they differ, the log
                # should say what was decided about.
                args=_mask(
                    frozen if late is None
                    else {k: str(v) for k, v in request.args.items()},
                    request.redact_args,
                ),
                origin=request.origin.value,
                turn=turn.turn_id,
                tainted=turn.is_tainted or args_tainted,
                taint_sources=[s.describe() for s in turn.taint] or None,
                taint_refs=turn.taint_refs or None,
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
            if self.on_session_detached is not None:
                self.on_session_detached(detached)

        # 2a. Resolution. An argument that would resolve after the prompt is
        #     built voids the argument binding an approval rests on, so it is
        #     refused outright rather than digested in its unresolved form.
        #     Placed after the kill switch and before every other check: a
        #     refusal here means the request was never coherent enough to
        #     decide about. See resolution.py.
        if late is not None:
            record("denied", reason=str(late), rule=late.rule)
            raise late

        # 2. Self-protection. 3/4/5. Containment, deny patterns, read-only roots.
        resolved_args = dict(frozen)
        path_facts: dict[str, ResolvedPath] = {}
        for arg_name in request.path_args:
            raw = frozen.get(arg_name)
            if raw is None:
                continue
            verdict = self._check_path(str(raw), writes=request.writes, tool=request.tool)
            if verdict.denied:
                record("denied", reason=verdict.reason, rule=verdict.rule)
                raise Denied(verdict.reason, rule=verdict.rule)
            resolved_args[arg_name] = str(verdict.path)
            path_facts[arg_name] = verdict.resolved

        # 2b. Expansion, for the same reason. The pattern is replaced by what
        #     it matched now, and every match goes through the same path
        #     checks — a glob is not a way to reach a path a literal argument
        #     could not.
        expansions: dict[str, tuple[str, ...]] = {}
        for arg_name in request.glob_args:
            raw = frozen.get(arg_name)
            if raw is None:
                continue
            try:
                matched = self._expand(str(raw), writes=request.writes, tool=request.tool)
            except Denied as exc:
                record("denied", reason=str(exc), rule=exc.rule or "glob.denied",
                       glob=str(raw))
                raise
            expansions[arg_name] = matched
            resolved_args[arg_name] = list(matched)

        # The digest an approval binds is taken over the *post*-resolution
        # arguments. Before Phase 4 it was taken over the raw ones, which was
        # a hole the same shape as the glob case and older: the prompt showed
        # the resolved path while the approval bound the string. A symlink
        # swapped between the prompt and the retry re-resolved to a different
        # file under a digest the approval still matched. Now it does not
        # match, and the user is asked again.
        args_digest = digest(resolved_args)

        # 5. Tool rules. Matched on resolved arguments so a rule keyed to a
        #    path cannot be dodged by spelling the path differently.
        tier, rule = self.config.tier_for_tool(request.tool, resolved_args)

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
            return self._issue(request, resolved_args, tier, rule, turn, path_facts,
                               expansions, via="auto")

        # CONFIRM.
        needs_fresh = turn.requires_fresh_approval(request.origin, args_tainted)

        # 7a. Approved in this turn, for these exact arguments. Valid whether
        #     or not the turn is tainted — the user saw the taint warning in
        #     the prompt and said yes anyway.
        if turn.find_approval(args_digest) is not None:
            record("granted", rule=rule, tier=tier.value, via="in_turn_approval")
            return self._issue(request, resolved_args, tier, rule, turn, path_facts,
                               expansions, via="in_turn_approval")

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
            return self._issue(request, resolved_args, tier, rule, turn, path_facts,
                               expansions, via="standing_grant")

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

    def approve(self, prompt: ApprovalPrompt, turn: TurnContext,
                *, channel: str = "unknown", device: Device | None = None) -> None:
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
        answered_at = device or turn.device
        self.audit.write(
            "approved",
            # Which channel said yes, and *where*. With more than one approval
            # surface, "was this a spoken token or a click?" is the first
            # question anyone asks after an incident, and a log that cannot
            # answer it is a log that gets a shrug. Phase 5 adds a phone, at
            # which point "the overlay approved it" stops saying whether the
            # person was at the desk — so the pair is recorded now, while
            # there is one device and the migration is free.
            channel=channel,
            device=answered_at.id or None,
            device_kind=answered_at.kind,
            # Recorded when the answer came from somewhere other than where
            # the turn is running. Permitted — approving from your pocket is
            # the point of a phone client — but it is the thing you would want
            # to grep for first, so it is a field rather than an inference.
            cross_device=(answered_at.known and turn.device.known
                          and answered_at.id != turn.device.id) or None,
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
        path_facts: dict[str, ResolvedPath],
        expansions: dict[str, tuple[str, ...]],
        via: str = "",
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
            path_facts=path_facts,
            expansions=expansions,
            via=via,
            _mint=_MINT,
        )

    def _expand(self, pattern: str, *, writes: bool, tool: str | None) -> tuple[str, ...]:
        """Turn a glob into the concrete file set it names, now.

        Anchored to the same base as a relative path argument, so a pattern's
        meaning is a property of the policy rather than of whichever process
        launched the server.

        A match that fails any path check denies the **whole call**, rather
        than being dropped from the set. Silently narrowing would mean the
        user approves a list that the layer already knew was not the list the
        assistant asked for, and a glob that happens to reach a credential
        file is a glob aimed at one.
        """
        base = self._resolution_base()
        raw = Path(pattern).expanduser()
        if raw.is_absolute():
            anchor, relative = Path(raw.anchor), raw.relative_to(raw.anchor)
        elif base is None:
            raise Denied(
                f"cannot expand {pattern!r}: no root is declared to anchor it to",
                rule="glob.unanchored",
            )
        else:
            anchor, relative = base, raw

        try:
            matches = sorted(anchor.glob(str(relative)))
        except (ValueError, OSError) as exc:
            raise Denied(f"cannot expand {pattern!r}: {exc}", rule="glob.invalid") from None

        out: list[str] = []
        for match in matches:
            verdict = self._check_path(str(match), writes=writes, tool=tool)
            if verdict.denied:
                raise Denied(
                    f"{pattern!r} expands to {match}, which is refused: {verdict.reason}",
                    rule=verdict.rule,
                )
            out.append(str(verdict.path))
        return tuple(out)

    def _resolution_base(self) -> Path | None:
        """Where a relative path argument is anchored.

        The first declared read+write root, not the process cwd. Phase 1's
        paths.py claimed the broker "always passes an explicit base" and then
        did not — harmless while nothing executed, but Step 1 made it live:
        an MCP server inherits its cwd from whatever launched it, so
        `fs.read("notes.md")` would mean a different file depending on the
        client's working directory. Anchoring to policy makes the meaning of
        a relative path a property of the config rather than of the launch.
        """
        for candidate in (self.config.roots, self.config.read_only_roots):
            if candidate:
                return candidate[0]
        return None

    def _check_path(self, raw: str, *, writes: bool, tool: str | None = None) -> "PathVerdict":
        resolved = resolve(raw, base=self._resolution_base())
        path = resolved.resolved

        # Self-protection beats everything, including containment. These paths
        # are inside a declared root by design — that is precisely the hole.
        # `tool` rather than `writes` is the key: `writes` is caller-declared,
        # and a mutator that forgets to declare itself must still be refused.
        breach = selfprotect.violation(path, tool=tool, config=self.config)
        if breach is not None:
            return PathVerdict(denied=True, path=path, reason=breach,
                               rule="self_protect", resolved=resolved)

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
                    resolved=resolved,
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
                resolved=resolved,
            )

        if writes and contained_by_any(path, self.config.read_only_roots) is not None:
            if contained_by_any(path, self.config.roots) is None:
                return PathVerdict(
                    denied=True,
                    path=path,
                    reason=f"{path} is in a read-only root; writes are never-tier there",
                    rule="roots.read_only",
                    resolved=resolved,
                )

        return PathVerdict(denied=False, path=path, reason="", rule="", resolved=resolved)


@dataclass(frozen=True)
class PathVerdict:
    denied: bool
    path: Path
    reason: str
    rule: str
    resolved: ResolvedPath | None = None
    """The resolver's full findings, including `tail_exists`. Carried onto the
    Grant so the executor picks its open flags from what was actually checked
    rather than re-statting and racing itself."""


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
