"""Autonomy modes: how much Jarvis may do without asking.

Three settings, one mechanism. The brief asks for `SUPERVISED`, `COPILOT` and
`AUTONOMOUS`, and the temptation is to implement them as a flag the broker
consults — a switch that says "skip the approval this time". That would be a
second policy path beside the real one, and the weaker of the two would
become the one that matters.

Instead a mode is **a set of standing grants**, issued through the machinery
that already exists. Everything that makes a standing grant safe therefore
applies to autonomy for free, without being re-derived:

    a tainted turn cannot see one        so a web page or a document the
                                         assistant read cannot spend the
                                         allowance — the hard invariant the
                                         brief demands, already enforced
    an unattended turn cannot see one    background work cannot self-approve
    another device cannot see one        a phone cannot spend the laptop's
    they die with the session            and the attendance latch is one-way
    they expire                          time-boxed by construction
    the kill switch destroys them        instantly, on the next call

## What never changes, in any mode

Three things are not parameters and have no "off":

  **Audit.** Every call is hash-chained regardless of mode. Autonomy changes
  whether a human is *asked*, never whether it is *recorded*.

  **The kill switch.** Checked first on every authorization and again at
  redemption, so a grant issued a second before a halt does not survive it.

  **The taint boundary.** Content the assistant read cannot by itself trigger
  a confirm-tier action, in any mode. `AUTONOMOUS` is not an exception; it is
  the mode where that boundary does the most work.

## What `AUTONOMOUS` deliberately does not reach

`shell.run` and the never-tier tools, always. Shell declares no `path_args`,
so it reaches the filesystem without self-protection, containment or the deny
patterns — the README has called it the largest hole in the layer since Phase
2. A mode that granted it from a dropdown would hand that hole to a dropdown.

Synthetic input — every `gui.*` verb that clicks, drags or types — is
withheld on the same grounds and was added when those tools arrived. A click
on "Send" and a keystroke of `cmd+delete` reach the whole machine without
passing a single path check, which makes the mouse a strictly wider hole than
the shell: the shell at least appears in the audit log as a command somebody
could read afterwards. See servers/control.py.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from jarvis.standing import Authority

if TYPE_CHECKING:
    from jarvis.broker import Broker
    from jarvis.provenance import TurnContext


class Mode(enum.Enum):
    SUPERVISED = "supervised"
    """Read-only tools run. Everything that writes, runs or clicks asks."""

    COPILOT = "copilot"
    """Non-destructive work inside the declared scope runs. Deleting, and
    anything that reaches outside the scope, asks."""

    AUTONOMOUS = "autonomous"
    """Everything the mode is allowed to grant runs, time-boxed and scoped.
    Still not `shell.run`, still not never-tier, still not a tainted turn."""

    @property
    def label(self) -> str:
        return self.value.upper()


NEVER_AUTOMATIC: frozenset[str] = frozenset({
    "shell.run",
    # Synthetic input, for the same reason as shell: it reaches past every
    # check the broker performs. `fs.delete` resolves its path, tests it
    # against the roots, refuses the credential patterns and names the file in
    # the log. `gui.hotkey("cmd+delete")` trashes whatever Finder had
    # selected, and Jarvis neither knows nor can know what that was. A
    # keyboard and a mouse are the union of every capability on the machine,
    # and no policy written at the tool layer narrows them.
    #
    # `gui.scroll` is absent on purpose: it is auto-tier, cannot activate a
    # control, and this list only governs confirm-tier tools anyway.
    "gui.click",
    "gui.double_click",
    "gui.right_click",
    "gui.drag",
    "gui.type_text",
    "gui.hotkey",
    # Navigating is an outbound request with a model-chosen URL, which makes
    # it the one verb here that can move data off the machine without any
    # file ever being read. `system.open_url` has carried that warning since
    # Phase 2; a mode that granted the headless equivalent would be worse,
    # because nothing is displayed for the user to notice.
    "browser.open",
    # Clicking and typing in a page submits forms, sends messages and
    # completes purchases. The page is untrusted content by definition, so
    # this is the one place where the thing being acted on and the thing that
    # might be steering the action are the same bytes.
    "browser.click",
    "browser.fill",
    "browser.press",
    # Scanning the machine is a read, and reads are usually auto-tier here.
    # This one is not like `fs.read`: it is bounded only by a clock, it ranges
    # over the whole home directory, and what it produces is durable and goes
    # into every later prompt. "Learn everything about me" is not something a
    # standing grant should cover, in any mode.
    "profile.scan",
})
"""Tools no mode will ever grant, whatever their tier says.

A denylist, which is usually the wrong shape — it is right here because the
set it guards is "every confirm-tier tool", which is open by design. A tool
added to policy.toml tomorrow should be eligible; the few that bypass the
path checks are the nameable exception."""

DESTRUCTIVE_HINTS: frozenset[str] = frozenset({"delete", "remove", "rm",
                                               "kill", "quit", "uninstall"})
"""Name fragments that mark a tool as destructive for `COPILOT`.

Matched on the tool's *name*, which Jarvis controls, not on its arguments,
which the model controls. A tool called `fs.delete` is destructive whatever
it is asked to delete; deciding from arguments would be deciding from
attacker-influenced input."""


@dataclass(frozen=True)
class Scope:
    """Where and for how long a mode's grants apply."""

    path_prefix: Path | None = None
    ttl_minutes: int = 60
    max_actions: int = 25

    def clamp(self) -> "Scope":
        """Bound what a client may ask for. A UI that posts ttl_minutes
        1_000_000 should get twelve hours, not permanence."""
        return Scope(path_prefix=self.path_prefix,
                     ttl_minutes=max(1, min(self.ttl_minutes, 720)),
                     max_actions=max(1, min(self.max_actions, 500)))


@dataclass
class AutonomyState:
    mode: Mode = Mode.SUPERVISED
    scope: Scope = field(default_factory=Scope)
    granted: tuple[str, ...] = ()
    withheld: tuple[str, ...] = ()
    actions_used: int = 0

    def to_wire(self) -> dict[str, Any]:
        return {"mode": self.mode.value, "label": self.mode.label,
                "granted": list(self.granted), "withheld": list(self.withheld),
                "scope": str(self.scope.path_prefix) if self.scope.path_prefix
                else "(all roots)",
                "ttl_minutes": self.scope.ttl_minutes,
                "actions_used": self.actions_used,
                "max_actions": self.scope.max_actions}


def eligible_tools(mode: Mode, broker: "Broker", names: list[str]) -> tuple[list[str], list[str]]:
    """Split the confirm-tier tools into what this mode grants and what it
    withholds. Returns (granted, withheld) with reasons folded into the
    second list's ordering — callers show both, so the user can see what the
    mode did *not* do as well as what it did."""
    granted, withheld = [], []
    for name in sorted(names):
        tier, _ = broker.config.tier_for_tool(name, {})
        if tier.value != "confirm":
            continue                       # auto already runs; never never does
        if name in NEVER_AUTOMATIC:
            withheld.append(name)
            continue
        if mode is Mode.SUPERVISED:
            withheld.append(name)
            continue
        if mode is Mode.COPILOT and _is_destructive(name):
            withheld.append(name)
            continue
        granted.append(name)
    return granted, withheld


def _is_destructive(tool: str) -> bool:
    leaf = tool.split(".")[-1].casefold()
    return any(hint in leaf for hint in DESTRUCTIVE_HINTS)


def apply(mode: Mode, broker: "Broker", turn: "TurnContext",
          tool_names: list[str], scope: Scope | None = None) -> AutonomyState:
    """Switch mode. Revokes first, then re-grants — never adds to what is live.

    Revoking first is what makes a mode change a *replacement* rather than an
    accumulation. Going COPILOT → SUPERVISED has to take allowances away, and
    a version that only added would silently keep them.
    """
    scope = (scope or Scope()).clamp()
    broker.standing.revoke_all()

    granted, withheld = eligible_tools(mode, broker, tool_names)
    prefix = scope.path_prefix
    if prefix is None and broker.config.roots:
        # Default to the first declared root rather than to everything.
        # Unscoped autonomy over every root is not something a dropdown
        # should hand out.
        prefix = broker.config.roots[0]

    for name in granted:
        broker.standing.add(
            name, reason=f"{mode.label} mode ({scope.ttl_minutes}m)",
            path_prefix=prefix, ttl=scope.ttl_minutes * 60,
            authority=Authority.MANUAL, device=turn.device,
        )

    broker.audit.write(
        "autonomy_mode", mode=mode.value, turn=turn.turn_id,
        device=turn.device.id or None, granted=granted or None,
        withheld=withheld or None,
        path_prefix=str(prefix) if prefix else None,
        ttl_minutes=scope.ttl_minutes, max_actions=scope.max_actions,
    )
    return AutonomyState(mode=mode, scope=Scope(prefix, scope.ttl_minutes,
                                                scope.max_actions),
                         granted=tuple(granted), withheld=tuple(withheld))
