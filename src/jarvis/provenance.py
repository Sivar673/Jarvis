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

## What Phase 4 changed here

Everything above is turn-scoped, and that was correct while nothing survived a
turn. Memory deliberately carries content forward, so a `TaintSource` now
carries an `entry`: the hash of the audit record written when the content
arrived. That hash is the durable half of provenance. The list in a
`TurnContext` still dies with the turn; the anchor in the log does not, and
`chain.py` resolves taint from it in turn 40 for content ingested in turn 1.

Note what did *not* get added: a taint field on anything storable. See
chain.py for why that distinction is the whole design.
"""

from __future__ import annotations

import enum
import hashlib
import uuid
from dataclasses import dataclass, field, replace
from typing import Any, Callable

from jarvis.device import UNKNOWN, Device
from jarvis.resolution import digest_args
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
    SCREEN = "screen"
    """What is on the display: captured pixels, or the accessibility tree.

    Its own channel rather than TOOL_RESULT because of who controls it.
    Every other channel names a thing Jarvis went and fetched — a path, a
    URL, a command. The screen is whatever happens to be in front of the
    user: a web page they opened, a notification that arrived mid-turn, a
    Slack message from someone else. Jarvis does not choose the content and
    cannot name its origin, so the locator can only say which display or
    which application it came from.

    That makes it the least attributable untrusted channel there is, which is
    exactly why it gets a name of its own in the approval prompt. "A file you
    read says to do this" and "something on your screen says to do this" are
    different sentences, and the user should get the right one.
    """

    MEMORY = "memory"
    """Content recalled from the durable store. Untrusted like any other
    channel — what makes it different is *when* it was untrusted. See
    chain.py; a recalled record's taint is resolved from the audit entry that
    created it, not from the turn doing the recalling."""


@dataclass(frozen=True)
class TaintSource:
    channel: Channel
    locator: str
    """Where it came from: a URL, an absolute path, a command line."""

    digest: str
    """SHA-256 of the ingested bytes, so the audit log can prove which
    content was in play without storing the content itself."""

    entry: str = ""
    """Hash of the audit entry recording this ingestion. The *anchor*.

    Empty means the ingestion was never written to the log — in-process use
    with no audit sink, mostly — and anything durable that references an
    unanchored source is treated as tainted regardless of what else it says.
    Fail closed: content whose arrival was never recorded cannot later be
    argued to have been clean.

    This is not a taint flag by another name. It says *where the record of the
    ingestion lives*, and the record is in a hash chain. Setting it to a
    friendlier value does not make anything clean; it makes the reference
    dangle, and a dangling reference resolves tainted.
    """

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


IngestRecorder = Callable[["TaintSource", "TurnContext"], str]
"""Writes one ingestion to the audit log and returns that entry's hash.

Injected rather than imported so `provenance.py` keeps knowing nothing about
storage. `chain.ProvenanceChain.recorder` is the implementation."""


__all__ = [
    "Approval", "Channel", "IngestRecorder", "TaintSource", "Trust",
    "TurnContext", "digest_args",
]
"""`digest_args` moved to resolution.py in Phase 4 Step 1 and is re-exported
here because "the digest an approval is bound to" is a provenance concept and
every existing caller imports it from this module. What changed is what it
refuses: see resolution.py. The old implementation fell back to `repr` for
anything it could not serialize, which digested a live object by its address."""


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

    device: Device = UNKNOWN
    """Which machine this turn is happening at.

    Derived from the transport by the service, never asserted by a client —
    see device.py. `UNKNOWN` for an in-process `TurnContext` nobody told,
    which holds no standing grants."""

    taint: list[TaintSource] = field(default_factory=list)
    recorder: IngestRecorder | None = field(default=None, repr=False)
    """Anchors each ingestion in the audit log. Set by whoever owns the log —
    `TurnRegistry` on the service side, `Broker.authorize` for in-process use.

    Optional because `TurnContext` must stay constructible in a test without a
    filesystem. Its absence is not silent: an unanchored source resolves
    tainted forever after, which is the safe direction."""

    _approvals: dict[str, "Approval"] = field(default_factory=dict, repr=False)

    @property
    def is_tainted(self) -> bool:
        return bool(self.taint)

    @property
    def taint_refs(self) -> list[str]:
        """Audit anchors for everything this turn has ingested."""
        return [s.entry for s in self.taint if s.entry]

    @property
    def taint_unanchored(self) -> bool:
        """True if anything ingested here was never written to the log."""
        return any(not s.entry for s in self.taint)

    def ingest(self, channel: Channel, locator: str, content: str | bytes) -> TaintSource:
        """Record untrusted content entering the turn.

        Call this at every boundary where tool output becomes context. If a
        channel forgets to call it, the boundary silently weakens — so the
        MCP server base class in Phase 2 calls it for every tool result
        rather than leaving it to individual tools.
        """
        source = TaintSource.of(channel, locator, content)
        if self.recorder is not None:
            source = replace(source, entry=self.recorder(source, self))
        self.taint.append(source)
        return source

    def carry(self, source: TaintSource) -> TaintSource:
        """Attach a source that was anchored somewhere else.

        Used by durable recall: the anchor for recalled content is a `recall`
        entry that references the entry which created the record, and writing
        a second `ingest` entry for the same event would put a link in the
        chain that points at nothing in particular. Recall builds its own
        anchor and hands the finished source here.

        Deliberately not a general "trust me" door: it takes a `TaintSource`,
        so the only thing it can do is *add* taint to a turn.
        """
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
