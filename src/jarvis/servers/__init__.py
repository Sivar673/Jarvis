"""Executors. Each is an MCP server; each takes a Grant, never a request.

    from jarvis.servers import fs, shell
    fs_server = fs.build(broker)
    result = fs_server.dispatch("fs.read", {"path": "..."}, turn)

`result` is an `Ingested` — the only type that reaches a transcript, and one
that cannot exist without `turn.ingest()` having run. See base.py for why
that is structural rather than conventional.
"""

from __future__ import annotations

from jarvis.servers.base import Ingested, ToolContractError, ToolServer

__all__ = ["Ingested", "ToolContractError", "ToolServer"]
