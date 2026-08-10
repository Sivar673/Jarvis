"""Provenance that outlives the turn that learned it.

Every boundary before Phase 4 is turn-scoped. `TurnRegistry` sweeps a turn
after `TURN_IDLE_SECONDS` and its taint dies with it, which was correct while
nothing survived a turn. Memory is the first component that deliberately
carries content forward, so the boundary would fail — open, and silently —
the moment a page read in turn 1 could be recalled in turn 40.

## Why there is no taint column

The obvious fix is a `tainted` field on each stored record. It is the wrong
one, and not marginally: a mutable provenance field on a writable store is a
laundering primitive. Ingest something hostile, write it to memory, edit one
boolean, recall it clean. The store is a file; anything that can write the
content can write the column next to it. A property that can be edited by the
thing it constrains is not a property, it is a comment.

So a record carries **no verdict at all**. It carries the hash of the audit
entry that created it, and taint is *resolved* by looking that entry up:

    memory record ──entry──▶ memory_write entry ──taint_refs──▶ ingest entries
                                    │                                  │
                              turn, tool, digest              channel, locator,
                                                              content digest

Laundering now requires making a *different* audit entry answer for this
record, and there are exactly three ways to try:

  edit the entry in place       its body no longer matches its own `hash`.
                                Caught at resolution, not only by `--verify`,
                                because resolution recomputes it.
  repoint the record at a
  cleaner existing entry        resolution is corroborated: the entry must be
                                a `memory_write`, must name *this* record id,
                                and must carry *this* content digest. A clean
                                entry about some other record does not match.
  forge a new entry             the chain's `prev` links mean an inserted or
                                rewritten line breaks every hash after it,
                                which is what `jarvis audit --verify` reports.

None of those are impossible — the user owns the disk, and `audit.jsonl` is
protected from *tools* by selfprotect.py, not from a human with an editor.
They are all *detectable*, which is the property the audit log has always
claimed and the one memory now leans on.

## Fail closed, in both directions

A reference that does not resolve — missing entry, altered body, wrong record
id, empty anchor — yields tainted *and* uncorroborated. Not an error: an
exception here would mean a corrupted log makes recall crash rather than
makes recall conservative, and the conservative answer is the useful one.

The reverse case matters just as much. Content the user typed, written to
memory in a clean turn, resolves untainted and stays usable — otherwise
recall would poison every turn it touched, standing grants would never
survive a memory lookup, and the feature would be switched off within a day.
The discrimination is between *content the assistant was told* and *content
the assistant read*, which is the same line the trust boundary has always
drawn. It is drawn here from a durable record instead of from live memory.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from jarvis.audit import AuditLog, record_hash
from jarvis.provenance import Channel, TaintSource, TurnContext

UNRESOLVED = "unresolved"


@dataclass(frozen=True)
class Provenance:
    """What the chain says about one durable thing.

    Note there is no constructor guard here and no need for one. A forged
    `Provenance` is not a capability: it is an *answer*, and the caller that
    forged it could equally have skipped asking. What matters is that the only
    code producing one from a stored record is `ProvenanceChain.resolve`, and
    that the record itself carries nothing but a reference.
    """

    entry: str
    """The audit hash this was resolved from. Empty when the reference was."""

    turn_id: str
    """The turn that created the record. May be long gone."""

    tainted: bool
    corroborated: bool
    """The entry exists, hashes correctly, and is about this exact record."""

    sources: tuple[str, ...] = ()
    """Human-readable taint sources, for the approval prompt: `web:https://…`"""

    reason: str = ""

    @property
    def trustworthy(self) -> bool:
        return self.corroborated and not self.tainted

    def describe(self) -> str:
        if not self.corroborated:
            return f"provenance unresolved ({self.reason})"
        if not self.tainted:
            return f"authored in turn {self.turn_id}"
        return f"derived from {', '.join(self.sources) or 'untrusted content'}"


class ChainIndex:
    """Hash → record, over the audit log, built by tailing the file.

    The log is append-only, so an index built once only ever needs the bytes
    added since. `get` refreshes on a miss rather than on a schedule: a lookup
    that would otherwise answer "no such entry" is exactly the moment the
    index might be stale, and a stale miss is a false tamper report.
    """

    def __init__(self, audit: AuditLog):
        self.audit = audit
        self._by_hash: dict[str, dict[str, Any]] = {}
        self._offset = 0
        self.refreshes = 0
        """Counted, not logged. The Phase 3 README predicted the audit writer
        becomes a throughput problem at memory-write rates; this is one of the
        numbers that prediction gets measured against."""

    def refresh(self) -> int:
        """Read whatever has been appended. Returns records added."""
        path: Path = self.audit.path
        if not path.exists():
            return 0
        added = 0
        self.refreshes += 1
        with path.open("rb") as handle:
            handle.seek(self._offset)
            data = handle.read()
        # Only whole lines. A partial trailing line is a write in flight; it
        # is left for the next refresh rather than parsed as truncated JSON.
        consumed = data.rfind(b"\n") + 1
        if consumed <= 0:
            return 0
        for raw in data[:consumed].splitlines():
            if not raw.strip():
                continue
            try:
                record = json.loads(raw)
            except json.JSONDecodeError:
                continue
            digest = record.get("hash")
            if isinstance(digest, str):
                self._by_hash[digest] = record
                added += 1
        self._offset += consumed
        return added

    def get(self, entry_hash: str) -> dict[str, Any] | None:
        if not entry_hash:
            return None
        record = self._by_hash.get(entry_hash)
        if record is None:
            self.refresh()
            record = self._by_hash.get(entry_hash)
        return record

    def __len__(self) -> int:
        return len(self._by_hash)


class ProvenanceChain:
    """Resolves durable provenance by lookup. The only producer of `Provenance`.

    Holds the audit log because both halves need it: anchoring writes an
    entry, resolving reads one. That is deliberate — a resolver that could not
    write would have to trust its caller to have anchored anything.
    """

    def __init__(self, audit: AuditLog):
        self.audit = audit
        self.index = ChainIndex(audit)

    # -- writing the chain ------------------------------------------------

    def recorder(self, source: TaintSource, turn: TurnContext) -> str:
        """`TurnContext.recorder`. One audit entry per ingestion, hash back.

        This is what makes taint anchorable at all: before Phase 4 an
        ingestion left no trace of its own — it appeared only as a
        `taint_sources` string on whatever decision happened next, which is
        not addressable and does not survive the turn.
        """
        return self.audit.write(
            "ingest",
            turn=turn.turn_id,
            channel=source.channel.value,
            locator=source.locator,
            digest=source.digest,
        )["hash"]

    def anchor(self, event: str, turn: TurnContext, **fields: Any) -> str:
        """Write an entry carrying this turn's provenance. Returns its hash.

        The returned hash is what a durable record stores. Everything needed
        to decide taint later is in the entry: the turn, whether that turn was
        tainted, and references to the ingestions responsible.
        """
        record = self.audit.write(
            event,
            turn=turn.turn_id,
            tainted=turn.is_tainted,
            taint_sources=[s.describe() for s in turn.taint] or None,
            taint_refs=turn.taint_refs or None,
            taint_unanchored=turn.taint_unanchored or None,
            **fields,
        )
        return record["hash"]

    # -- reading the chain ------------------------------------------------

    def resolve(
        self,
        entry_hash: str,
        *,
        expect_event: str | None = None,
        expect: dict[str, Any] | None = None,
    ) -> Provenance:
        """Answer for one reference. Never raises; unresolvable means tainted.

        `expect` is what makes the reference non-transferable. Pointing a
        record at some other, cleaner entry is only useful if that entry
        answers for this record, and the caller states here what "answers for
        this record" means — the record id and the digest of its content.
        """
        if not entry_hash:
            return Provenance("", "", tainted=True, corroborated=False,
                              reason="record carries no audit reference")

        record = self.index.get(entry_hash)
        if record is None:
            return Provenance(entry_hash, "", tainted=True, corroborated=False,
                              reason=f"audit entry {entry_hash[:12]} not found")

        if record_hash(record) != entry_hash:
            # Editing the entry in place. The chain's `prev` links would catch
            # this at verify time; catching it here means the edit does not
            # even work in the window before anyone runs verify.
            return Provenance(entry_hash, str(record.get("turn", "")), tainted=True,
                              corroborated=False,
                              reason="audit entry body does not match its hash")

        if expect_event is not None and record.get("event") != expect_event:
            return Provenance(entry_hash, str(record.get("turn", "")), tainted=True,
                              corroborated=False,
                              reason=(f"audit entry is {record.get('event')!r}, "
                                      f"not {expect_event!r}"))

        for key, value in (expect or {}).items():
            if record.get(key) != value:
                return Provenance(
                    entry_hash, str(record.get("turn", "")), tainted=True,
                    corroborated=False,
                    reason=(f"audit entry {entry_hash[:12]} is about "
                            f"{key}={record.get(key)!r}, not {value!r}"),
                )

        return self._verdict(entry_hash, record)

    def _verdict(self, entry_hash: str, record: dict[str, Any]) -> Provenance:
        """Taint from the *shape* of the entry, not from a field that states it.

        The entry carries a `tainted` boolean because the log has to stay
        greppable, but the verdict is not read off it. It is derived from
        whether the entry references any ingestion — which is what taint
        actually means — so that a boolean is never the thing standing between
        hostile content and a standing grant, even inside a hashed record.

        The boolean is still consulted, in one direction only: it may add
        taint, never remove it. An entry claiming taint with nothing to point
        at is incoherent, which is what a half-finished edit looks like.
        """
        turn_id = str(record.get("turn", ""))
        sources = tuple(str(s) for s in (record.get("taint_sources") or ()))
        refs = [str(r) for r in (record.get("taint_refs") or ())]

        if record.get("taint_unanchored"):
            return Provenance(entry_hash, turn_id, tainted=True, corroborated=True,
                              sources=sources or (UNRESOLVED,),
                              reason="an ingestion in the creating turn was never logged")

        # A reference to an ingestion *is* the taint. There is no content
        # inspection here and there must not be: classification by content is
        # not a boundary, which is the reason provenance is tracked by channel
        # in the first place.
        for ref in refs:
            if self.index.get(ref) is None:
                return Provenance(entry_hash, turn_id, tainted=True, corroborated=True,
                                  sources=sources or (UNRESOLVED,),
                                  reason=(f"ingestion {ref[:12]} referenced by this "
                                          f"record is missing from the log"))

        if refs:
            return Provenance(entry_hash, turn_id, tainted=True, corroborated=True,
                              sources=sources,
                              reason="created in a turn that processed untrusted content")

        if record.get("tainted") or sources:
            return Provenance(entry_hash, turn_id, tainted=True, corroborated=False,
                              sources=sources or (UNRESOLVED,),
                              reason=("entry claims taint but references no ingestion; "
                                      "it has been partially rewritten"))

        return Provenance(entry_hash, turn_id, tainted=False, corroborated=True,
                          reason="created in a turn that processed nothing untrusted")

    # -- carrying it into a live turn -------------------------------------

    def readmit(
        self,
        turn: TurnContext,
        provenance: Provenance,
        *,
        locator: str,
        digest: str,
    ) -> TaintSource | None:
        """Bring recalled content back into a live turn, taint and all.

        Returns the source added, or None when the record resolved trustworthy
        and nothing needed adding. This is the join between the durable half
        and the turn-scoped half: after this, every existing check — the
        approval prompt's taint section, `requires_fresh_approval`,
        `StandingGrants.find` — works on turn-40 content ingested in turn 1
        without knowing that anything unusual happened.

        The new source is anchored to a fresh `recall` entry that references
        the record's own entry, so the chain from turn 40 back to the hostile
        page in turn 1 is walkable in the log afterwards.
        """
        if provenance.trustworthy:
            return None
        entry = self.audit.write(
            "recall",
            turn=turn.turn_id,
            locator=locator,
            digest=digest,
            memory_entry=provenance.entry,
            tainted=True,
            corroborated=provenance.corroborated,
            reason=provenance.reason,
            taint_refs=[provenance.entry] if provenance.entry else None,
            taint_sources=list(provenance.sources) or None,
        )["hash"]
        return turn.carry(TaintSource(
            channel=Channel.MEMORY,
            locator=locator,
            digest=digest,
            entry=entry,
        ))


@dataclass
class Anchored:
    """A value plus the audit entry that vouches for it.

    Used by the store in Step 2, defined here because the pairing is the point
    of this module: nothing durable travels without its reference.
    """

    value: Any
    entry: str
    fields: dict[str, Any] = field(default_factory=dict)
