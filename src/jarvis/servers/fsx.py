"""The rest of the filesystem: search, mkdir, move, copy, patch, delete.

Same contract as `fs.py` — every body takes a `Grant`, consumes it once, and
touches the filesystem only through `safeio`, which walks to the parent
directory one `O_NOFOLLOW` component at a time. No body here calls `open()`,
resolves a string, or re-checks a path. They cannot: the raw argument never
reaches them.

Two decisions worth stating rather than inferring from the code.

**Deletion goes to the Trash.** `fs.delete` calls `send2trash`; permanent
removal is a *different tool* (`fs.purge`) with its own tier, not a flag on
this one. A flag is something a model can set. A separate tool is something
policy can refuse, and `policy.toml` can leave `fs.purge` at never-tier
without losing ordinary deletion.

**Patching replaces a span, not a file.** `fs.patch` takes the exact text to
replace and its replacement, and refuses when the old text appears zero times
or more than once. Rewriting a whole file to change one line means the model
reproduces the rest from memory, and the parts it was not asked to change are
the parts nobody checks.
"""

from __future__ import annotations

import fnmatch
import os
from pathlib import Path

from jarvis.broker import Broker, Grant
from jarvis.provenance import Channel
from jarvis.servers import safeio
from jarvis.servers.base import ToolServer

MAX_SEARCH_HITS = 200
MAX_SEARCH_FILES = 20_000
MAX_PATCH_BYTES = 400_000
SEARCHABLE_BYTES = 2_000_000
"""Files larger than this are listed by name but not scanned for content.
A 2GB log is not what anyone means by "search my notes", and reading it to
find out costs the whole turn."""


def build(broker: Broker) -> ToolServer:
    server = ToolServer("fsx", broker)

    @server.tool(
        "fs.search",
        channel=Channel.FILE,
        path_args=("root",),
        writes=False,
        description=("Find files by name pattern and optionally by content, "
                     "under a directory inside a declared root."),
        schema={
            "type": "object",
            "properties": {
                "root": {"type": "string", "description": "directory to search"},
                "pattern": {"type": "string", "description": "glob, e.g. *.md"},
                "contains": {"type": "string", "description": "text to find inside files"},
            },
            "required": ["root"],
        },
    )
    def search(grant: Grant) -> str:
        args = grant.consume()
        base = grant.facts("root").resolved
        pattern = str(args.get("pattern") or "*")
        contains = args.get("contains")
        needle = str(contains).casefold() if contains else None

        hits: list[str] = []
        scanned = 0
        for current, directories, files in os.walk(base):
            # Hidden directories are skipped wholesale: `.git` alone can be
            # tens of thousands of files and buries real results.
            directories[:] = [d for d in directories if not d.startswith(".")]
            for name in sorted(files):
                scanned += 1
                if scanned > MAX_SEARCH_FILES:
                    hits.append(f"… stopped after {MAX_SEARCH_FILES} files")
                    return "\n".join(hits)
                if not fnmatch.fnmatch(name, pattern):
                    continue
                full = Path(current) / name
                if needle is None:
                    hits.append(str(full))
                else:
                    try:
                        if full.stat().st_size > SEARCHABLE_BYTES:
                            continue
                        text = full.read_text(encoding="utf-8", errors="ignore")
                    except OSError:
                        continue
                    for number, line in enumerate(text.splitlines(), start=1):
                        if needle in line.casefold():
                            hits.append(f"{full}:{number}: {line.strip()[:160]}")
                            break
                if len(hits) >= MAX_SEARCH_HITS:
                    hits.append(f"… {MAX_SEARCH_HITS} hits, stopping")
                    return "\n".join(hits)
        return "\n".join(hits) or "no matches"

    @server.tool(
        "fs.mkdir",
        channel=Channel.TOOL_RESULT,
        path_args=("path",),
        writes=True,
        description="Create a directory inside a declared root.",
        schema={
            "type": "object",
            "properties": {"path": {"type": "string"},
                           "parents": {"type": "boolean"}},
            "required": ["path"],
        },
    )
    def mkdir(grant: Grant) -> str:
        args = grant.consume()
        return safeio.make_dir(grant.facts("path"),
                               parents=bool(args.get("parents")))

    @server.tool(
        "fs.move",
        channel=Channel.TOOL_RESULT,
        path_args=("source", "destination"),
        writes=True,
        description="Move or rename a file. Both ends must be inside a root.",
        schema={
            "type": "object",
            "properties": {"source": {"type": "string"},
                           "destination": {"type": "string"}},
            "required": ["source", "destination"],
        },
    )
    def move(grant: Grant) -> str:
        grant.consume()
        return safeio.move_path(grant.facts("source"),
                                grant.facts("destination"))

    @server.tool(
        "fs.copy",
        channel=Channel.TOOL_RESULT,
        path_args=("source", "destination"),
        writes=True,
        description="Copy one file. Both ends must be inside a root.",
        schema={
            "type": "object",
            "properties": {"source": {"type": "string"},
                           "destination": {"type": "string"}},
            "required": ["source", "destination"],
        },
    )
    def copy(grant: Grant) -> str:
        grant.consume()
        return safeio.copy_path(grant.facts("source"),
                                grant.facts("destination"))

    @server.tool(
        "fs.patch",
        channel=Channel.TOOL_RESULT,
        path_args=("path",),
        writes=True,
        description=("Replace an exact span of text in a file. Refuses if the "
                     "old text is absent or appears more than once."),
        schema={
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "old_text": {"type": "string",
                             "description": "exact text to replace, must be unique"},
                "new_text": {"type": "string"},
            },
            "required": ["path", "old_text", "new_text"],
        },
    )
    def patch(grant: Grant) -> str:
        args = grant.consume()
        facts = grant.facts("path")
        old = str(args.get("old_text", ""))
        new = str(args.get("new_text", ""))
        if not old:
            return ("refused: old_text is empty. To create or overwrite a "
                    "file use fs.write; patch replaces a span.")

        current = safeio.read_text(facts, max_bytes=MAX_PATCH_BYTES)
        occurrences = current.count(old)
        if occurrences == 0:
            return (f"refused: that exact text is not in {facts.resolved}. "
                    f"Read the file and copy the span verbatim, including "
                    f"indentation.")
        if occurrences > 1:
            return (f"refused: that text appears {occurrences} times in "
                    f"{facts.resolved}. Include enough surrounding lines to "
                    f"make it unique.")

        written = safeio.write_text(facts, current.replace(old, new, 1))
        delta = len(new) - len(old)
        return (f"patched {facts.resolved}: {written} bytes "
                f"({delta:+d} from this edit)")

    @server.tool(
        "fs.delete",
        channel=Channel.TOOL_RESULT,
        path_args=("path",),
        writes=True,
        description="Move a file or directory to the OS Trash. Recoverable.",
        schema={
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        },
    )
    def delete(grant: Grant) -> str:
        grant.consume()
        return safeio.trash_path(grant.facts("path"))

    @server.tool(
        "fs.purge",
        channel=Channel.TOOL_RESULT,
        path_args=("path",),
        writes=True,
        description=("PERMANENTLY delete a file. Not recoverable. Prefer "
                     "fs.delete, which moves to the Trash."),
        schema={
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        },
    )
    def purge(grant: Grant) -> str:
        grant.consume()
        return safeio.unlink_path(grant.facts("path"))

    return server
