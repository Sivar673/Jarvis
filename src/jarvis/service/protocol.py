"""Wire format for the broker service.

Newline-delimited JSON over a unix domain socket. No dependency, no schema
compiler, and `nc -U` plus `jq` is a working debugger — the same reasoning
that made the audit log JSONL.

## What crosses the wire, and what deliberately does not

Crosses:  the request (tool, args, origin), the turn id, and the verdict.
Does not: taint, session state, and the grant itself.

That list is the whole security argument for the service. Taint stays on the
broker side keyed by `turn_id`, so a client cannot understate it — there is no
field for it here, and adding one is the change a reviewer would have to
notice. Session state stays on the broker side, so two clients are in one
session without a file. And a grant stays on the broker side because a
serialized grant is a forgeable grant; what crosses is an opaque handle to it.

## Handles

`Grant` in-process was unforgeable-by-accident because `Broker.authorize` was
the only constructor. Over a wire that argument evaporates: JSON is JSON, and
a client that can write `{"tier": "auto"}` can write anything.

So the verdict carries a handle — 32 hex characters from `secrets` — and the
authorization it names lives in the service. An executor redeems the handle to
get the resolved arguments. Redemption is single-use and bound to the
connection that asked, so a stolen handle is useless to the thief and a
replayed one is dead.

**Handles are secrets and must be treated like one.** Phase 2 built an ingest
chokepoint that puts every tool result *and every error message* into the
model's context. A handle appearing in an exception string would therefore be
handed to the component this whole system exists to contain. `redact()` below
exists for that, the audit log redacts the field, and no refusal message in
this package quotes a handle.
"""

from __future__ import annotations

import json
import re
import secrets

from jarvis.display import MAX_TAINT_SOURCES, shown
from dataclasses import dataclass, field
from typing import Any

PROTOCOL_VERSION = 1
HANDLE_BYTES = 16
"""128 bits. Guessing is not the interesting attack — theft is, which is why
handles are also connection-bound — but there is no reason to make guessing
cheap."""

_HANDLE_RE = re.compile(r"\b[0-9a-f]{32}\b")


def new_handle() -> str:
    return secrets.token_hex(HANDLE_BYTES)


def redact(text: str) -> str:
    """Strip anything handle-shaped from a string bound for a log or a model.

    Applied to every message this package emits. It is a belt-and-braces
    measure: no code here puts a handle in a message, and this catches the one
    that gets added later.
    """
    return _HANDLE_RE.sub("<handle:redacted>", text)


class ProtocolError(Exception):
    """Malformed frame. Always fatal to the connection, never to the service."""


# -- framing -------------------------------------------------------------


def encode(message: dict[str, Any]) -> bytes:
    return (json.dumps(message, separators=(",", ":"), default=str) + "\n").encode()


def decode(line: bytes) -> dict[str, Any]:
    try:
        message = json.loads(line)
    except json.JSONDecodeError as exc:
        raise ProtocolError(f"not JSON: {exc}") from None
    if not isinstance(message, dict):
        raise ProtocolError("frame must be an object")
    return message


# -- verdicts ------------------------------------------------------------


@dataclass(frozen=True)
class TaintWire:
    channel: str
    locator: str
    digest: str

    def describe(self) -> str:
        return f"{self.channel}:{self.locator}"


@dataclass(frozen=True)
class PromptWire:
    """An approval prompt as the client sees it.

    Carries the concrete arguments, because both approval channels are
    required to show them: the voice gate speaks them and the overlay renders
    them. A prompt that omitted its arguments would turn an approval into a
    rubber stamp.

    This is also the *only* structure either channel may render an approval
    from — see service/server.py and the overlay's renderer. The model does
    not contribute to it.
    """

    tool: str
    args: dict[str, Any]
    args_digest: str
    tier: str
    origin: str
    turn_id: str
    reason: str
    taint: list[TaintWire] = field(default_factory=list)

    def render(self) -> str:
        """Same escaping as `ApprovalPrompt.render`, and for the same reason.

        This is the copy the voice gate speaks and the CLI prints on the far
        side of the socket. Two renderers that disagree about what a value
        looks like is two different prompts for one approval."""
        lines = [f"Approve {shown(self.tool)}?", f"  tier:   {self.tier}",
                 f"  origin: {self.origin}"]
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

    def to_wire(self) -> dict[str, Any]:
        return {
            "tool": self.tool, "args": self.args, "args_digest": self.args_digest,
            "tier": self.tier, "origin": self.origin, "turn_id": self.turn_id,
            "reason": self.reason,
            "taint": [{"channel": t.channel, "locator": t.locator,
                       "digest": t.digest} for t in self.taint],
        }

    @staticmethod
    def from_wire(raw: dict[str, Any]) -> "PromptWire":
        return PromptWire(
            tool=raw["tool"], args=raw.get("args", {}),
            args_digest=raw["args_digest"], tier=raw["tier"],
            origin=raw["origin"], turn_id=raw["turn_id"],
            reason=raw.get("reason", ""),
            taint=[TaintWire(**t) for t in raw.get("taint", [])],
        )

    @staticmethod
    def from_prompt(prompt) -> "PromptWire":
        return PromptWire(
            tool=prompt.tool, args=dict(prompt.args),
            args_digest=prompt.args_digest, tier=prompt.tier.value,
            origin=prompt.origin.value, turn_id=prompt.turn_id,
            reason=prompt.reason,
            taint=[TaintWire(channel=s.channel.value, locator=s.locator,
                             digest=s.digest) for s in prompt.taint],
        )


@dataclass(frozen=True)
class Verdict:
    """What `authorize` answers. Exactly one of the three outcomes."""

    granted: bool
    handle: str | None = None
    tier: str = ""
    rule: str = ""
    via: str = ""
    prompt: PromptWire | None = None
    denied_reason: str = ""
    denied_rule: str = ""
    halted: bool = False

    @property
    def needs_approval(self) -> bool:
        return not self.granted and self.prompt is not None

    def to_wire(self) -> dict[str, Any]:
        return {
            "granted": self.granted, "handle": self.handle, "tier": self.tier,
            "rule": self.rule, "via": self.via,
            "prompt": self.prompt.to_wire() if self.prompt else None,
            "denied_reason": self.denied_reason, "denied_rule": self.denied_rule,
            "halted": self.halted,
        }

    @staticmethod
    def from_wire(raw: dict[str, Any]) -> "Verdict":
        prompt = raw.get("prompt")
        return Verdict(
            granted=raw["granted"], handle=raw.get("handle"),
            tier=raw.get("tier", ""), rule=raw.get("rule", ""),
            via=raw.get("via", ""),
            prompt=PromptWire.from_wire(prompt) if prompt else None,
            denied_reason=raw.get("denied_reason", ""),
            denied_rule=raw.get("denied_rule", ""),
            halted=raw.get("halted", False),
        )
