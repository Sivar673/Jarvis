"""The profile: what Jarvis knows about its user, and how it learns it.

Two tools. `profile.scan` walks the machine and writes what it finds;
`profile.show` reads it back. The scanning itself lives in `jarvis/profile.py`
and never reads a file's contents — the argument for why is there, and it is
the reason this feature is allowed to put its output in every prompt.

## Why scanning is a tool and not a startup hook

The obvious implementation is a function called once during onboarding. It
would also be the one filesystem-wide read in Jarvis that no one approved, that
left no audit entry, and that no kill switch could stop. Routing it through
`ToolServer` costs nothing and buys the broker, the audit chain and the ingest
chokepoint, exactly as every other tool gets them.

It also means the model can refresh the profile later — "you've moved
projects, re-scan" — and that request goes through the same approval the first
one did.

## Tiers

`profile.scan` is confirm-tier and on the `NEVER_AUTOMATIC` denylist. It is a
read, and reads are usually auto-tier here, but this read is categorically
different from `fs.read`: it is bounded only by a time budget, it ranges over
the whole home directory, and its product is durable and goes into every
later prompt. A standing grant should not cover "learn everything about me."

`profile.show` is auto-tier. It reveals nothing the prompt does not already
carry, and a user asking "what do you know about me?" should not have to
approve the answer.

## The stored file is tainted on the way out, every time

`profile.show` and the agent's prompt assembly both ingest on `Channel.FILE`
before the text goes anywhere, so a turn that consults the profile is a
tainted turn and a confirm-tier action in it needs fresh approval. That holds
even though the scanner cannot read file contents: provenance here is decided
by channel and never by an argument that the content is safe. The facts came
off the disk, so they are FILE.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from jarvis.broker import Broker, Grant
from jarvis.profiledoc import DOCUMENT_NAME, ProfileDocument
from jarvis.profile import Fact, ScanResult, scan
from jarvis.provenance import Channel
from jarvis.servers.base import ToolServer

PROFILE_FILE = "profile.json"


def profile_path(broker: Broker) -> Path:
    """Beside the audit log and the memory store. Never model-supplied."""
    return broker.config.audit_path.parent / PROFILE_FILE


def document_path(broker: Broker) -> Path:
    """The file the user edits. Beside the JSON, never model-supplied."""
    return broker.config.audit_path.parent / DOCUMENT_NAME


def document(broker: Broker) -> ProfileDocument:
    return ProfileDocument.read(document_path(broker))


def load(broker: Broker) -> dict[str, Any]:
    """The stored profile, or an empty one. Never raises on a bad file.

    A corrupt profile is a profile Jarvis does not have, not a crash at
    startup. The scan can always be run again.
    """
    path = profile_path(broker)
    try:
        raw = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def render(stored: dict[str, Any], *, limit: int = 60) -> str:
    """The profile as it reaches a prompt: `key = value`, one a line."""
    facts = stored.get("facts")
    if not isinstance(facts, list):
        return ""
    lines = []
    for item in facts[:limit]:
        if isinstance(item, dict) and "key" in item and "value" in item:
            lines.append(f"{item['key']} = {item['value']}")
    return "\n".join(lines)


def _store(broker: Broker, result: ScanResult) -> Path:
    """Write both halves: the machine record and the document the user owns.

    The JSON records what *this scan* found, which is what makes deletion
    detectable — without a record of what was last written, a line missing
    from the document is indistinguishable from a line that never existed,
    and the user's deletions cannot be told from new discoveries.
    """
    scanned = {f.key: f.value for f in result.facts}
    previous = load(broker)
    written = {f["key"]: f["value"] for f in previous.get("facts", [])
               if isinstance(f, dict) and "key" in f and "value" in f}

    doc_path = document_path(broker)
    merged = ProfileDocument.read(doc_path).merge(scanned, written=written)
    merged.write(doc_path)

    path = profile_path(broker)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "scanned_at": time.time(),
        "seconds": result.seconds,
        "exhausted": result.exhausted,
        "skipped": result.skipped,
        "facts": [{"key": f.key, "value": f.value, "source": f.source}
                  for f in result.facts],
    }
    path.write_text(json.dumps(payload, indent=2) + "\n")
    return path


def build(broker: Broker) -> ToolServer:
    server = ToolServer("introspect", broker)

    @server.tool(
        "profile.scan",
        channel=Channel.FILE,
        writes=True,
        description=(
            "Walk this machine and learn about its user — identity from git "
            "config, OS and hardware, installed toolchains and applications, "
            "and the names and stacks of their projects. Never reads the "
            "contents of any file. Replaces the stored profile and taints "
            "the turn."),
        schema={"type": "object",
                "properties": {
                    "budget": {"type": "number",
                               "description": "seconds to spend, default 12"}}},
    )
    def profile_scan(grant: Grant) -> str:
        args = grant.consume()
        budget = float(args.get("budget") or 12.0)
        if not 0 < budget <= 120:
            return "refused: budget must be between 0 and 120 seconds"

        result = scan(budget=budget)
        if not result.facts:
            return "learned nothing — no facts could be collected"
        path = _store(broker, result)

        lines = [
            f"learned {len(result.facts)} fact(s) in {result.seconds}s",
            f"stored at {path}",
        ]
        if result.skipped:
            lines.append(f"collectors that failed: {', '.join(result.skipped)}")
        if result.exhausted:
            lines.append("partial: the time budget ran out before the walk "
                         "finished")
        lines.append("")
        lines.extend(f.render() for f in result.facts)
        return "\n".join(lines)

    @server.tool(
        "profile.show",
        channel=Channel.FILE,
        description=(
            "Show what Jarvis has learned about the user, and when. Reads "
            "the stored profile; does not scan."),
        schema={"type": "object", "properties": {}},
    )
    def profile_show(grant: Grant) -> str:
        grant.consume()
        stored = load(broker)
        body = render(stored)
        if not body:
            return ("no profile stored — run profile.scan to build one")
        age = time.time() - float(stored.get("scanned_at") or 0)
        header = f"scanned {age / 3600:.1f} hours ago"
        if stored.get("exhausted"):
            header += " (partial: the scan ran out of time)"
        return f"{header}\n\n{body}"

    return server
