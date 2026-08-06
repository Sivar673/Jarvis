"""The trust boundary.

The rule from the spec: content the assistant did not author may inform a
response, but must never by itself trigger a confirm-tier action.

Mechanically that is enforced in three places, and this module owns the state
all three read:

  1. Ingestion. Everything that enters the assistant's context from outside
     the chat box — web pages, file contents, command stdout, browser DOM,
     email bodies — is recorded here as a TaintSource against the current
     turn. Nothing decides whether it "looks dangerous"; classification by
     content is not a boundary, so provenance is tracked by *channel*.

  2. Argument stamping. When a tool argument is derived from ingested
     content rather than typed by the user, the caller stamps it. The broker
     treats a stamped argument as taint even on an otherwise clean turn,
     which catches the case where a URL read three turns ago supplies the
     recipient address today.

  3. Approval. Broker.authorize consults `TurnContext.requires_fresh_approval`.
     A tainted turn cannot satisfy a confirm-tier call with a standing grant;
     it needs an in-turn approval carrying the exact argument digest, and the
     prompt shown to the user names the taint sources. See broker.py.

What this deliberately does not do is try to prove that a specific byte of
untrusted text caused a specific argument. Precise dataflow taint through an
LLM is not achievable, so the model here is conservative: once a turn touches
untrusted content, every confirm-tier action in that turn is treated as
potentially attacker-influenced.
"""

from __future__ import annotations

import enum
import hashlib
import json
import uuid
from dataclasses import dataclass, field
from typing import Any

from jarvis.tiers import Origin


class Trust(enum.Enum):
    USER = "user"
    """Typed by the user into the chat interface. The only trusted channel."""

    UNTRUSTED = "untrusted"
    """Everything observed through a tool, without exception."""


class Channel(enum.Enum):
    """How untrusted content arrived. Recorded so the approval prompt can
    tell the user *what* influenced the request they are being asked about."""

    WEB = "web"
    FILE = "file"
    SHELL_OUTPUT = "shell_output"
    BROWSER_DOM = "browser_dom"
    EMAIL = "email"
    TOOL_RESULT = "tool_result"


@dataclass(frozen=True)
class TaintSource:
    channel: Channel
    locator: str
    """Where it came from: a URL, an absolute path, a command line."""

    digest: str
    """SHA-256 of the ingested bytes, so the audit log can prove which
    content was in play without storing the content itself."""

    def describe(self) -> str:
        return f"{self.channel.value}:{self.locator}"

    @staticmethod
    def of(channel: Channel, locator: str, content: str | bytes) -> "TaintSource":
        raw = content.encode() if isinstance(content, str) else content
        return TaintSource(
            channel=channel,
            locator=locator,
            digest=hashlib.sha256(raw).hexdigest()[:16],
        )


def digest_args(args: dict[str, Any]) -> str:
    """Stable digest of a call's arguments.

    An approval is bound to this value, so approving "send mail to alice"
    cannot be replayed to send mail to mallory. Keys are sorted and the
    encoding is canonical; non-JSON values fall back to repr, which is stable
    enough for the dataclasses and paths actually passed here.
    """
    canonical = json.dumps(args, sort_keys=True, default=repr, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


@dataclass
class TurnContext:
    """One conversational turn. Created when the user sends a message, and
    discarded when the assistant's reply completes.

    Taint accumulates within a turn and does not survive it — but arguments
    stamped as taint-derived carry across turns on their own, which is what
    keeps a fresh turn from laundering old untrusted content.
    """

    turn_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    user_present: bool = True
    """False for background/proactive turns. Those cannot approve anything."""

    session_id: str | None = None
    """Which attended session this turn belongs to; None until adopted.

    Standing grants are owned by a session, not by the process. A turn that
    belongs to a different session — or to none, because the process outlived
    the session that issued them — cannot see them. `StandingGrants.attach`
    stamps this on the first attended turn it sees. See standing.py."""

    taint: list[TaintSource] = field(default_factory=list)
    _approvals: dict[str, "Approval"] = field(default_factory=dict, repr=False)

    @property
    def is_tainted(self) -> bool:
        return bool(self.taint)

    def ingest(self, channel: Channel, locator: str, content: str | bytes) -> TaintSource:
        """Record untrusted content entering the turn.

        Call this at every boundary where tool output becomes context. If a
        channel forgets to call it, the boundary silently weakens — so the
        MCP server base class in Phase 2 calls it for every tool result
        rather than leaving it to individual tools.
        """
        source = TaintSource.of(channel, locator, content)
        self.taint.append(source)
        return source

    def requires_fresh_approval(self, origin: Origin, args_tainted: bool) -> bool:
        """The core predicate. True when a standing grant is not enough.

        A confirm-tier call needs in-turn, argument-bound approval when any of:
          - untrusted content entered this turn
          - an argument was stamped as derived from untrusted content
          - the assistant inferred the action rather than being asked
          - no user is present (background turn)
        """
        return (
            self.is_tainted
            or args_tainted
            or origin is not Origin.USER_DIRECTED
            or not self.user_present
        )

    def record_approval(self, approval: "Approval") -> None:
        self._approvals[approval.args_digest] = approval

    def find_approval(self, args_digest: str) -> "Approval | None":
        return self._approvals.get(args_digest)


@dataclass(frozen=True)
class Approval:
    """Proof the user said yes, in this turn, to these exact arguments.

    Minted only by the approval broker after the user answers a prompt. It is
    bound to turn_id and args_digest, so it cannot be replayed across turns or
    onto mutated arguments.
    """

    turn_id: str
    tool: str
    args_digest: str
    granted_at: float
    prompt_shown: str
