"""One local document, which the user owns and may edit.

Rithish wants Jarvis to see everything on his Mac without picking folders,
and wants all of it kept "in one local document he can edit to delete
anything."

The second half is the hard half. A document you can edit is easy; a
document whose edits *survive* is not. The obvious implementation rescans
and overwrites, and then deleting a line achieves nothing — it comes back
the next time the scan runs, and the user learns that the delete button is
a lie. That is worse than having no document at all, because it looks like
control.

## How a deletion sticks

Three pieces of state, and the distinction between them is the whole design:

  `written`     what the last scan put in the file
  `present`     what is in the file now, after any editing
  `tombstones`  keys the user has removed, remembered forever

A key in `written` but not in `present` was deleted by the user. It is added
to `tombstones`, and no later scan may re-add it. Tombstones accumulate and
are never cleared by a scan — only by the user deleting the tombstone line
itself, which is why they live in the document too, under their own
heading, rather than hidden in a JSON file beside it.

A key whose *value* differs from what was written is a correction, not a
deletion. The user's text wins and keeps winning: the scan may not overwrite
a line the user has rewritten. Jarvis saying "you work mainly in Rust" when
you have told it otherwise, every time it rescans, is the same broken
promise in a quieter form.

## Why Markdown and not JSON

The JSON profile is still written, because the audit chain and the tools
want structure. But the thing the user is invited to edit has to be a thing
a person can edit without a parser in their head: a heading, a list, one
fact per line. If editing the document requires care not to break it, it is
not really editable.

Parsing is deliberately forgiving. A line that does not look like a fact is
left alone and carried through untouched, so notes the user writes in the
margin survive a rescan. The format is a convention for Jarvis, not a
contract the user can violate.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

__all__ = ["ProfileDocument", "DOCUMENT_NAME"]

DOCUMENT_NAME = "profile.md"

_FACT = re.compile(r"^- +([A-Za-z0-9_.\-]+) += +(.*)$")
_TOMBSTONE = re.compile(r"^- +([A-Za-z0-9_.\-]+)\s*$")

_FACTS_HEAD = "## What Jarvis knows"
_REMOVED_HEAD = "## Removed by you"

_PREAMBLE = """# What Jarvis knows about you

This file is yours. Delete any line you do not want Jarvis to see and it
will stay deleted — a later scan will not put it back. Correct a line and
your wording wins; a scan will not overwrite it.

Nothing here is read from inside your files. Jarvis learns from the names of
things, from what is installed, and from the output of a few fixed commands.
Anything that looked like a Social Security number, a card, a bank account,
a passport or a key was never written down at all.

Lines you add yourself are kept.
"""


@dataclass
class ProfileDocument:
    """The editable profile, and the memory of what the user has removed."""

    facts: dict[str, str] = field(default_factory=dict)
    tombstones: set[str] = field(default_factory=set)
    notes: list[str] = field(default_factory=list)
    existed: bool = False
    """Was there a file to read?

    The difference between *no document* and *an empty document* is the
    difference between "nothing has been written yet" and "the user deleted
    everything", and `merge` cannot tell them apart without being told.

    Getting this wrong is not subtle in its effect but is silent in its
    arrival: the first deep scan against an existing JSON record read an
    absent document as a total deletion and tombstoned the user's name,
    email, login and machine — 23 facts — while reporting success.
    """

    # -- reading -----------------------------------------------------------

    @classmethod
    def parse(cls, text: str) -> "ProfileDocument":
        doc = cls()
        section = None
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith("## "):
                section = (
                    "facts" if stripped.startswith(_FACTS_HEAD)
                    else "removed" if stripped.startswith(_REMOVED_HEAD)
                    else None
                )
                continue

            if section == "facts":
                match = _FACT.match(stripped)
                if match:
                    doc.facts[match.group(1)] = match.group(2).strip()
                    continue
                # Not a fact: a note the user wrote. Keep it verbatim.
                if stripped and not stripped.startswith("#"):
                    doc.notes.append(line.rstrip())
            elif section == "removed":
                match = _TOMBSTONE.match(stripped)
                if match:
                    doc.tombstones.add(match.group(1))
        return doc

    @classmethod
    def read(cls, path: Path) -> "ProfileDocument":
        """Never raises: an unreadable document is an absent one."""
        try:
            doc = cls.parse(path.read_text())
        except OSError:
            return cls(existed=False)
        doc.existed = True
        return doc

    # -- merging -----------------------------------------------------------

    def merge(self, scanned: dict[str, str], *,
              written: dict[str, str] | None = None) -> "ProfileDocument":
        """Fold a new scan into this document, honouring what the user did.

        `written` is what the previous scan put in the file. Without it this
        cannot tell a line the user deleted from a line that simply did not
        exist before, so it is required for deletions to be detected at all
        — passing nothing means the first merge trusts the document as it
        stands and only adds.
        """
        written = written or {}
        merged = ProfileDocument(tombstones=set(self.tombstones),
                                 notes=list(self.notes), existed=True)

        # A key the last scan wrote, now absent: the user removed it — but
        # only if there was a document for them to remove it from. Without
        # this guard a first scan beside an existing JSON record reads an
        # absent file as a deletion of everything in it.
        if self.existed:
            for key in written:
                if key not in self.facts:
                    merged.tombstones.add(key)

        for key, value in self.facts.items():
            # The user's wording survives, including a correction to a value
            # the scan produced.
            merged.facts[key] = value

        for key, value in scanned.items():
            if key in merged.tombstones:
                continue
            if key in self.facts and self.facts[key] != written.get(key):
                continue        # user rewrote this line; leave it alone
            merged.facts[key] = value

        return merged

    # -- writing -----------------------------------------------------------

    def render(self) -> str:
        out = [_PREAMBLE, _FACTS_HEAD, ""]
        for key in sorted(self.facts):
            out.append(f"- {key} = {self.facts[key]}")
        if self.notes:
            out.append("")
            out.extend(self.notes)
        if self.tombstones:
            out += ["", _REMOVED_HEAD, "",
                    "Jarvis will not learn these again. Delete a line here to",
                    "let it be rediscovered.", ""]
            out += [f"- {key}" for key in sorted(self.tombstones)]
        return "\n".join(out).rstrip() + "\n"

    def write(self, path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(self.render())
        return path

    def for_prompt(self, limit: int = 80) -> str:
        """What reaches the model: the user's document, not the raw scan."""
        lines = [f"{k} = {self.facts[k]}" for k in sorted(self.facts)[:limit]]
        return "\n".join(lines)
