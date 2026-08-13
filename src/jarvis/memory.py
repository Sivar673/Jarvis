"""The memory tier. Two tiers, one provenance model, no taint column.

Server-side from day one. The store is owned by `BrokerService` and reached
over the same socket as everything else, so Phase 5 moving the host is a
change of address rather than a rewrite: a phone client asks the broker to
remember something exactly as the laptop does, and there is still one store,
one audit log and one session.

## Two tiers

    working    this session's context. In memory, bounded, cleared when the
               session detaches — the same latch that destroys standing
               grants, for the same reason. Accepts tainted content, because
               "the page I read four turns ago" informing this turn *is* the
               tier's purpose.

    durable    written deliberately, on disk, outlives everything. Refuses
               tainted content by default. "The assistant is still thinking
               about a page it read" and "the assistant permanently believes
               what a page said" are different propositions and only the
               first one is worth the risk.

Both carry provenance identically, and both hand it back on every read. The
tiers differ in what may enter them and how long it stays, not in how much is
known about where it came from.

## Retrieval cannot drop provenance

The requirement was that a retrieval path returning content without its audit
reference should not compile. Python has no way to make that literally true,
so it is made *structurally awkward in the one direction that matters*:

  - `recall()` returns `Recalled`, never `str`.
  - `Recalled` has no public content attribute. The text is reachable only
    through `read(turn)`.
  - `read(turn)` readmits the record's provenance into that turn before it
    returns anything. Applying taint is not a second step a caller can
    forget; it is fused to the only way of getting the text.
  - `Recalled` is minted by this module alone, like `Grant` and `Ingested`.
  - `repr()` shows the provenance and not the content, so the text does not
    reach a log or a traceback by accident.

The remaining hole is `record._content`, which a determined caller can touch.
That is the same hole `Ingested` has and it is answered the same way: a source
check asserts nothing outside this module reads it. Python has no enforcement
boundary inside a process; the claim is that ordinary code cannot get content
without taint, not that hostile code cannot.

## What earns a durable write

Not the assistant's judgement, and not the user's yes on its own. Two
independent gates, in this order:

  1. **The tool tier.** `memory.write` is a tool like any other and
     `policy.toml` gives it a tier. Whether a human is asked is decided by the
     machinery that decides it for `fs.write`, `git.push` and everything else.

  2. **Admission.** `[memory.durable]` in `policy.toml` says what is
     *eligible*, and it runs after approval rather than instead of it. A user
     approving a write does not make hostile content a long-term belief —
     approval is about this action, admission is about what the store is
     allowed to become.

The rules are config, not a prompt buried here, which is the point. See
`config.TierPolicy`.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

from jarvis.audit import AuditLog
from jarvis.chain import Provenance, ProvenanceChain
from jarvis.config import MemoryPolicy, TierPolicy
from jarvis.errors import Denied
from jarvis.provenance import TurnContext
from jarvis.tiers import Origin

WORKING = "working"
DURABLE = "durable"

_RECALL_MINT = object()
"""Private to this module. `Recalled.__post_init__` requires it."""


class MemoryRefused(Denied):
    """Admission said no. A `Denied` so every existing caller handles it."""

    def __init__(self, message: str, *, rule: str):
        super().__init__(message, rule=rule)


def content_digest(content: str) -> str:
    return hashlib.sha256(content.encode()).hexdigest()[:16]


@dataclass(frozen=True)
class MemoryRecord:
    """One remembered thing, as stored.

    Note the whole field list, because what is absent is the design: there is
    **no taint field, no trust field, no verdict of any kind**. `entry` is the
    hash of the audit record that created this one, and everything anyone
    wants to know about provenance is resolved from it. See chain.py for why a
    mutable provenance column on a writable store is a laundering primitive.
    """

    key: str
    record_id: str
    content: str
    entry: str
    """Audit hash of the `memory_write` that created this record."""

    tier: str
    written_at: float

    @property
    def digest(self) -> str:
        return content_digest(self.content)

    def to_wire(self) -> dict[str, Any]:
        return {"key": self.key, "record_id": self.record_id,
                "content": self.content, "entry": self.entry,
                "tier": self.tier, "written_at": self.written_at}

    @staticmethod
    def from_wire(raw: dict[str, Any]) -> "MemoryRecord":
        return MemoryRecord(
            key=str(raw["key"]), record_id=str(raw["record_id"]),
            content=str(raw["content"]), entry=str(raw.get("entry", "")),
            tier=str(raw.get("tier", DURABLE)),
            written_at=float(raw.get("written_at", 0.0)),
        )


@dataclass(frozen=True)
class Recalled:
    """A record retrieved, with its provenance already resolved.

    The content is not an attribute you read. It comes out of `read(turn)`,
    which readmits provenance into that turn on the way. That fusion is the
    whole reason this type exists rather than returning strings.
    """

    key: str
    tier: str
    provenance: Provenance
    written_at: float
    _content: str = field(repr=False)
    _readmit: Callable[[TurnContext, "Recalled"], None] = field(repr=False)
    _mint: Any = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if self._mint is not _RECALL_MINT:
            raise Denied(
                "Recalled is constructible only by MemoryStore.recall; content "
                "reaching a caller by any other route carries no provenance",
                rule="memory.forged_recall",
            )

    @property
    def suspect(self) -> bool:
        """The store and the log disagree about this record.

        Returned rather than refused, deliberately. A tampered record is
        tainted, so it cannot trigger a confirm-tier action by itself, and
        that is the same posture every tool result gets. Refusing outright
        would mean a corrupted log makes memory unreadable, which trades a
        containable problem for an outage.
        """
        return not self.provenance.corroborated

    def read(self, turn: TurnContext) -> str:
        """The only way to the text. Readmits provenance into `turn` first."""
        self._readmit(turn, self)
        return self._content

    def preview(self, limit: int = 60) -> str:
        """A length and a digest, for a prompt or a listing. Never the text."""
        return (f"{self.key} ({len(self._content)}B, "
                f"{content_digest(self._content)}) — {self.provenance.describe()}"
                )[:limit + 80]

    def __repr__(self) -> str:
        return (f"Recalled(key={self.key!r}, tier={self.tier!r}, "
                f"provenance={self.provenance.describe()!r}, content=<withheld>)")


class MemoryStore:
    """Both tiers. Owned by the service; never reached from a client directly.

    The durable tier is an append-only JSONL file: a rewrite of a key appends
    a new record and a forget appends a tombstone, so the file is a log rather
    than a mutable document. That is not for tamper-evidence — the audit chain
    does that — it is so a write cannot lose a neighbouring record through a
    partial rewrite, and so `--verify` style reasoning about the store is
    possible later.
    """

    def __init__(
        self,
        path: Path,
        policy: MemoryPolicy,
        chain: ProvenanceChain,
        audit: AuditLog,
    ):
        self.path = path
        self.policy = policy
        self.chain = chain
        self.audit = audit
        self._working: list[MemoryRecord] = []
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            # 0600 from the moment it exists. The store holds whatever the
            # user asked to be remembered; it is not world-readable like the
            # policy file, which is why it is `secret` in selfprotect.py.
            os.close(os.open(self.path, os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600))

    # -- writing ---------------------------------------------------------

    def write(
        self,
        key: str,
        content: str,
        *,
        tier: str,
        turn: TurnContext,
        origin: Origin,
    ) -> MemoryRecord:
        """Remember something. Raises `MemoryRefused` if admission says no."""
        if tier not in (WORKING, DURABLE):
            raise MemoryRefused(f"unknown memory tier {tier!r}", rule="memory.tier")
        rules = self.policy.tier(tier)
        self._admit(key, content, tier=tier, rules=rules, turn=turn, origin=origin)

        record_id = f"mem-{uuid.uuid4().hex[:10]}"
        digest = content_digest(content)
        # Anchor before persisting. The reverse order can leave a record whose
        # reference names nothing, which resolves tainted — safe, but useless.
        # An orphaned audit entry is merely noise.
        entry = self.chain.anchor(
            "memory_write", turn,
            record_id=record_id, content_digest=digest, key=key, tier=tier,
            origin=origin.value, bytes=len(content),
        )
        record = MemoryRecord(key=key, record_id=record_id, content=content,
                              entry=entry, tier=tier, written_at=time.time())

        if tier == WORKING:
            self._working = [r for r in self._working if r.key != key]
            self._working.append(record)
            if len(self._working) > rules.max_entries:
                del self._working[: len(self._working) - rules.max_entries]
        else:
            self._append(record.to_wire())
        return record

    def forget(self, key: str, *, turn: TurnContext) -> int:
        """Tombstone every record under `key`. Returns how many were live."""
        live = [r for r in self._live() if r.key == key]
        self._working = [r for r in self._working if r.key != key]
        if any(r.tier == DURABLE for r in live):
            self.chain.anchor("memory_forget", turn, key=key,
                              count=sum(1 for r in live if r.tier == DURABLE))
            self._append({"key": key, "tombstone": True, "written_at": time.time()})
        return len(live)

    def clear_working(self, reason: str) -> int:
        """Drop the session tier. Called when the session detaches.

        Working memory is session state, and the session latch is one-way for
        the same reason standing grants are: coming back to the keyboard is a
        new session, not a resumed one.
        """
        count = len(self._working)
        self._working.clear()
        if count:
            self.audit.write("memory_working_cleared", count=count, reason=reason)
        return count

    # -- admission -------------------------------------------------------

    def _admit(
        self,
        key: str,
        content: str,
        *,
        tier: str,
        rules: TierPolicy,
        turn: TurnContext,
        origin: Origin,
    ) -> None:
        """Every rule from `policy.toml`, in one place, refusing with a reason.

        Refusals name the config key that produced them. An operator who
        tightened a rule and then wondered why nothing is remembered should be
        told which line they wrote.
        """
        def refuse(reason: str, rule: str) -> None:
            self.audit.write("memory_refused", key=key, tier=tier, rule=rule,
                             reason=reason, turn=turn.turn_id,
                             bytes=len(content), origin=origin.value)
            raise MemoryRefused(f"{tier} memory refused {key!r}: {reason}", rule=rule)

        if not key or len(key) > 128:
            refuse("a key must be between 1 and 128 characters",
                   "memory.admission.key")
        if len(content) > rules.max_bytes:
            refuse(f"{len(content)}B exceeds max_bytes={rules.max_bytes}",
                   "memory.admission.max_bytes")
        if rules.require_user_present and not turn.user_present:
            refuse("no user is present (require_user_present)",
                   "memory.admission.user_present")
        if not rules.allow_inferred and origin is not Origin.USER_DIRECTED:
            refuse(f"the write was {origin.value}, not user-directed "
                   f"(allow_inferred = false)",
                   "memory.admission.inferred")
        if not rules.allow_tainted and turn.is_tainted:
            sources = ", ".join(s.describe() for s in turn.taint[:3])
            refuse(f"this turn processed untrusted content ({sources}) and "
                   f"allow_tainted = false for this tier",
                   "memory.admission.tainted")
        folded = content.casefold()
        for pattern in rules.deny_content:
            if pattern in folded:
                # Named without quoting the surrounding content: the refusal
                # travels back through the ingest chokepoint into the model's
                # context, and echoing a secret to explain why it was refused
                # would be an unusually direct own goal.
                refuse(f"content matches deny_content pattern {pattern!r}",
                       "memory.admission.deny_content")

        if tier == DURABLE and len(list(self._durable_live())) >= rules.max_entries:
            refuse(f"the durable store already holds max_entries="
                   f"{rules.max_entries} records; forget something first",
                   "memory.admission.full")

    # -- reading ---------------------------------------------------------

    def recall(
        self,
        *,
        key: str | None = None,
        contains: str | None = None,
        tier: str | None = None,
        limit: int = 10,
    ) -> list[Recalled]:
        """Look records up and resolve each one's provenance.

        Retrieval is deliberately dumb — exact key, or a substring, newest
        first. The interesting problem in a memory tier is what earns a write,
        not what ranks highly on a read, and a clever retriever here would be
        a second place for content to influence behaviour.
        """
        out: list[Recalled] = []
        for record in sorted(self._live(), key=lambda r: r.written_at, reverse=True):
            if tier is not None and record.tier != tier:
                continue
            if key is not None and record.key != key:
                continue
            if contains is not None and contains.casefold() not in record.content.casefold():
                continue
            if self._expired(record):
                continue
            out.append(self._resolve(record))
            if len(out) >= limit:
                break
        return out

    def _resolve(self, record: MemoryRecord) -> Recalled:
        """The single construction site for `Recalled`.

        `expect` is what makes the reference non-transferable: the entry must
        be a `memory_write`, about this record id, carrying this content's
        digest. A record edited in the store file no longer matches the digest
        the log recorded, so tampering with the *content* is caught here just
        as tampering with the *entry* is.
        """
        provenance = self.chain.resolve(
            record.entry,
            expect_event="memory_write",
            expect={"record_id": record.record_id, "content_digest": record.digest},
        )
        return Recalled(
            key=record.key, tier=record.tier, provenance=provenance,
            written_at=record.written_at,
            _content=record.content, _readmit=self._readmit, _mint=_RECALL_MINT,
        )

    def _readmit(self, turn: TurnContext, recalled: Recalled) -> None:
        """Bring one record's provenance into the turn reading it.

        Called from `Recalled.read` and nowhere else. A trustworthy record
        adds nothing — otherwise every lookup would poison its turn and
        standing grants would never survive one.
        """
        self.chain.readmit(
            turn, recalled.provenance,
            locator=f"memory:{recalled.key}",
            digest=content_digest(recalled._content),
        )

    def integrity(self) -> list[tuple[str, str]]:
        """(key, reason) for every live record whose provenance does not
        resolve. For `jarvis memory --verify`; nothing depends on it."""
        return [(r.key, self._resolve(r).provenance.reason)
                for r in self._live()
                if not self._resolve(r).provenance.corroborated]

    # -- storage ---------------------------------------------------------

    def _append(self, payload: dict[str, Any]) -> None:
        line = json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n"
        fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, line.encode())
            os.fsync(fd)
        finally:
            os.close(fd)

    def _durable_live(self) -> Iterable[MemoryRecord]:
        """Replay the log: last write per key wins, tombstones remove."""
        current: dict[str, MemoryRecord] = {}
        if not self.path.exists():
            return []
        with self.path.open("rb") as handle:
            for raw in handle:
                if not raw.strip():
                    continue
                try:
                    payload = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                key = str(payload.get("key", ""))
                if payload.get("tombstone"):
                    current.pop(key, None)
                    continue
                try:
                    current[key] = MemoryRecord.from_wire(payload)
                except (KeyError, TypeError, ValueError):
                    continue
        return list(current.values())

    def _live(self) -> list[MemoryRecord]:
        return list(self._durable_live()) + list(self._working)

    def _expired(self, record: MemoryRecord) -> bool:
        rules = self.policy.tier(record.tier)
        if not rules.ttl_days:
            return False
        return time.time() - record.written_at > rules.ttl_days * 86_400

    def stats(self) -> dict[str, int]:
        return {"working": len(self._working),
                "durable": len(list(self._durable_live()))}
