"""MCP stdio transport, and the reason fd 1 is not where you left it.

An MCP stdio server speaks JSON-RPC over its own stdout. That makes fd 1 a
*protocol channel*, not an output stream — and it means anything in the
process that writes to fd 1 is injecting frames into the conversation with
the client. A stray `print()` in a tool, a library that logs to stdout on
import, a subprocess that inherits fd 1: each of those is content entering
the client's context without passing through `turn.ingest()`.

`base.py` redirects `sys.stdout` and `sys.stderr` around every tool body,
which catches `print()`. It does not catch `os.write(1, ...)`, a C extension
writing to the fd, or a child process that inherited it — those are below
Python's stream objects.

So the fd itself moves. At startup:

    1. `dup(1)` to a fresh descriptor. The JSON-RPC writer holds *that*, and
       nothing else in the process has a reference to it.
    2. `dup2(2, 1)`. Fd 1 now points at stderr.

After that, `os.write(1, ...)` from anywhere — tool body, library, inherited
child — lands on stderr, where it is noise in a log rather than a frame in
the protocol. There is no fd left in the process that reaches the client
except the private one this module closes over.

This is the fourth item in base.py's structural argument, and it is the only
one that cannot be made in pure Python.
"""

from __future__ import annotations

import json
import os
import sys
from typing import Any, Callable

from jarvis.errors import KillSwitchEngaged
from jarvis.provenance import TurnContext
from jarvis.servers.base import ToolServer
from jarvis.tiers import Origin

PROTOCOL_VERSION = "2024-11-05"


class StdioTransport:
    """Owns the only descriptor that reaches the client."""

    def __init__(self, stdout_fd: int | None = None, stdin: Any = None):
        if stdout_fd is None:
            stdout_fd = self._capture_stdout()
        self._out = stdout_fd
        self._in = stdin if stdin is not None else sys.stdin

    @staticmethod
    def _capture_stdout() -> int:
        """Take fd 1 away from the process and point it at stderr."""
        private = os.dup(1)
        os.set_inheritable(private, False)
        os.dup2(2, 1)
        # Rebind Python's stream too, so buffered writes that were queued
        # against the old fd 1 do not surface on the protocol channel.
        sys.stdout = sys.stderr
        return private

    def send(self, message: dict[str, Any]) -> None:
        payload = (json.dumps(message, separators=(",", ":")) + "\n").encode()
        written = 0
        while written < len(payload):
            written += os.write(self._out, payload[written:])

    def messages(self):
        for line in self._in:
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                self.send(_error(None, -32700, "parse error"))


def serve(
    server: ToolServer,
    *,
    turn_factory: Callable[[], TurnContext],
    transport: StdioTransport | None = None,
    origin: Origin = Origin.INFERRED,
) -> None:
    """Run the JSON-RPC loop until stdin closes.

    `turn_factory` is supplied by the host, which is the component that knows
    when a turn begins and whether a user is present. The server does not
    invent turns: a server that created its own `TurnContext` could create one
    with `user_present=True` and hand itself the autonomy switch.
    """
    transport = transport or StdioTransport()
    turn = turn_factory()

    for message in transport.messages():
        method = message.get("method")
        mid = message.get("id")

        if method == "initialize":
            transport.send(_ok(mid, {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": f"jarvis-{server.name}", "version": "0.2.0"},
            }))
        elif method == "notifications/initialized":
            continue
        elif method == "tools/list":
            transport.send(_ok(mid, {"tools": server.manifest()}))
        elif method == "tools/call":
            params = message.get("params") or {}
            try:
                result = server.dispatch(
                    params.get("name", ""),
                    params.get("arguments") or {},
                    turn,
                    origin=origin,
                )
            except KillSwitchEngaged as exc:
                # Not a tool result. The loop ends; the client sees the halt
                # and there is nothing further to reason about.
                transport.send(_error(mid, -32000, f"halted: {exc}"))
                return
            transport.send(_ok(mid, {
                "content": [{"type": "text", "text": result.text}],
                "isError": not result.ok,
            }))
        else:
            transport.send(_error(mid, -32601, f"method not found: {method}"))


def _ok(mid: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def _error(mid: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}
