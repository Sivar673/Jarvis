"""Registering external MCP tools as ordinary Jarvis tools.

Each discovered tool becomes a `ToolSpec` on a normal `ToolServer`, which
means it goes through `Broker.authorize`, lands in the hash-chained log, and
has its result ingested — none of which the MCP server can opt out of,
because it never sees any of that machinery.

The tier comes from `policy.toml` like everything else, and an unlisted tool
falls to `default_tier`, which is `never`. A newly discovered MCP tool is
therefore inert until someone writes a rule for it. `missing_rules()` prints
the rules to paste.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from jarvis.broker import Broker, Grant
from jarvis.mcpclient import MCPConnection, MCPError, MCPTool, describe, load_config
from jarvis.provenance import Channel
from jarvis.servers.base import ToolServer


class MCPBridge:
    """Owns the connections and the server that fronts them."""

    def __init__(self, broker: Broker, config_path: Path):
        self.broker = broker
        self.config_path = Path(config_path).expanduser()
        self.connections: dict[str, MCPConnection] = {}
        self.failures: dict[str, str] = {}
        self.server = ToolServer("mcp", broker)

    def start(self) -> dict[str, Any]:
        """Launch every enabled server and register what they offer.

        One server failing does not stop the others. A calendar server that
        will not start should cost the calendar, not the whole tool surface.
        """
        started, tools = [], 0
        for spec in load_config(self.config_path):
            if not spec.enabled:
                continue
            connection = MCPConnection(spec)
            try:
                discovered = connection.start()
            except MCPError as exc:
                self.failures[spec.name] = str(exc)
                connection.stop()
                continue
            self.connections[spec.name] = connection
            for tool in discovered:
                self._register(connection, tool)
                tools += 1
            started.append(spec.name)
        return {"servers": started, "tools": tools, "failures": dict(self.failures)}

    def _register(self, connection: MCPConnection, tool: MCPTool) -> None:
        name = tool.qualified
        if name in self.server._tools:
            return

        @self.server.tool(
            name,
            # TOOL_RESULT, not a channel of its own: an MCP server is another
            # process whose output the assistant did not author, which is the
            # same category as a shell result.
            channel=Channel.TOOL_RESULT,
            writes=True,
            description=describe(tool),
            schema=tool.schema or {"type": "object", "properties": {}},
        )
        def body(grant: Grant) -> str:
            # Closes over `_register`'s own parameters, which are rebound on
            # every call — so each tool gets its own connection without the
            # default-argument trick. That trick was the first attempt and
            # `ToolServer` refused it: a body takes exactly one parameter,
            # the Grant, and the check exists so a body cannot be handed a
            # turn or a server by a future edit. Working around a contract
            # that is doing its job would have been the wrong fix.
            return connection.call(tool.name, dict(grant.consume()))

    def missing_rules(self) -> list[str]:
        """TOML for every discovered tool that policy has no rule for.

        These are inert until pasted in — `default_tier` is `never` — so this
        is the list of things the user has to decide about, in the form they
        decide about them.
        """
        lines = []
        for name in sorted(self.server._tools):
            tier, rule = self.broker.config.tier_for_tool(name, {})
            if rule.startswith("default="):
                lines.append(f'[[tools]]\ntool = "{name}"\ntier = "confirm"')
        return lines

    def status(self) -> dict[str, Any]:
        return {
            "config": str(self.config_path),
            "configured": self.config_path.exists(),
            "servers": sorted(self.connections),
            "tools": sorted(self.server._tools),
            "failures": dict(self.failures),
            "needs_rules": len(self.missing_rules()),
        }

    def stop(self) -> None:
        for connection in self.connections.values():
            connection.stop()
        self.connections.clear()
