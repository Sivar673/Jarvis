"""The filesystem MCP server: `fs.read` and `fs.write`.

Every body here is the same three lines in a different order:

    args = grant.consume()          # one-shot; the resolved paths, not raw
    facts = grant.facts("path")     # what the resolver found, incl. tail_exists
    safeio.<op>(facts, ...)         # O_NOFOLLOW walk, flags chosen by facts

Note what is missing. No `os.path` calls, no `open()`, no re-resolution, no
`Path.exists()` check. The body has one input — the Grant — and it does not
have enough information to do anything unauthorized even if it tried: the raw
user string never reaches it, and `path_facts` only contains arguments the
broker actually checked.

`grant.consume()` is called exactly once per body and its result is used for
everything. Calling it twice raises, which is the point: a body cannot read
the arguments, do something, then read them again after a state change.
"""

from __future__ import annotations

from jarvis.broker import Broker, Grant
from jarvis.provenance import Channel
from jarvis.servers import safeio
from jarvis.servers.base import ToolServer

MAX_READ_BYTES = 200_000
MAX_LIST_ENTRIES = 500


def build(broker: Broker) -> ToolServer:
    server = ToolServer("fs", broker)

    @server.tool(
        "fs.read",
        channel=Channel.FILE,
        path_args=("path",),
        writes=False,
        description="Read a UTF-8 text file inside a declared root.",
        schema={
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        },
    )
    def read(grant: Grant) -> str:
        grant.consume()
        return safeio.read_text(grant.facts("path"), max_bytes=MAX_READ_BYTES)

    @server.tool(
        "fs.write",
        channel=Channel.TOOL_RESULT,
        path_args=("path",),
        writes=True,
        description="Write a UTF-8 text file inside a declared root.",
        schema={
            "type": "object",
            "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
            "required": ["path", "content"],
        },
    )
    def write(grant: Grant) -> str:
        args = grant.consume()
        facts = grant.facts("path")
        written = safeio.write_text(facts, args.get("content", ""))
        # The result is deliberately a bare confirmation. Echoing the content
        # back would round-trip attacker-supplied text through the transcript
        # a second time for no benefit — it is ingested either way, but there
        # is no reason to double the surface.
        return f"wrote {written} bytes to {facts.resolved}"

    @server.tool(
        "fs.list",
        channel=Channel.FILE,
        path_args=("path",),
        writes=False,
        description="List a directory inside a declared root.",
        schema={
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        },
    )
    def listdir(grant: Grant) -> str:
        grant.consume()
        return safeio.list_dir(grant.facts("path"), limit=MAX_LIST_ENTRIES)

    @server.tool(
        "fs.stat",
        channel=Channel.FILE,
        path_args=("path",),
        writes=False,
        description="Size, type and modification time of a path in a root.",
        schema={
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        },
    )
    def stat(grant: Grant) -> str:
        grant.consume()
        return safeio.stat_path(grant.facts("path"))

    return server
