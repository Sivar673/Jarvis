"""The brief, as a tool the agent can call.

Read-only and AUTO-tier: it reads the user's own calendar and reminders on
their own machine and sends nothing anywhere. Its output is ingested on
`Channel.FILE` like any other tool's, because a calendar event title is
attacker-controllable — anyone who can send a meeting invitation can put
text in it, and that text reaching the model unmarked is exactly the hole
the trust boundary exists to close.
"""

from __future__ import annotations

from jarvis.brief import gather, render
from jarvis.broker import Broker, Grant
from jarvis.provenance import Channel
from jarvis.servers.base import ToolServer


def build(broker: Broker, settings=None) -> ToolServer:
    server = ToolServer("agenda", broker)

    @server.tool(
        "agenda.today",
        channel=Channel.FILE,
        writes=False,
        description=(
            "What today looks like: calendar events, reminders due, and "
            "Canvas coursework if it is configured. Reads this machine's "
            "own calendar; sends nothing. Says which sources it could not "
            "read rather than reporting an empty day."),
        schema={"type": "object",
                "properties": {
                    "days": {"type": "integer",
                             "description": "how far ahead, default 1"}}},
    )
    def agenda_today(grant: Grant) -> str:
        args = grant.consume()
        days = int(args.get("days") or 1)
        if not 1 <= days <= 30:
            raise ValueError(f"days must be 1-30, got {days}")
        return render(gather(settings, days=days))

    return server
