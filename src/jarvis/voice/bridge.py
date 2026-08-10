"""Connects a `VoicePipeline` to the broker service.

The pipeline knows about audio and the broker knows about permission, and
neither should learn about the other. This is the seam:

  outbound   the pipeline's transcript, tool calls and results become events
             the overlay can render. All display-only — nothing here reaches
             a policy decision.

  inbound    `wake_requested` from the overlay's global hotkey becomes
             `pipeline.trigger()`, which is the same method a wake-word
             detection calls.

## Why the hotkey goes through the broker at all

The overlay and the voice loop are separate processes and neither can call the
other. They already share exactly one thing — the broker — so routing the
hotkey through it avoids inventing a second IPC channel whose security
properties nobody has thought about. The event authorizes nothing: it asks a
microphone to open, and the turn that follows goes through the same checks as
any other.

## What this deliberately does not forward

Approval prompts. Those are published by the broker itself, from a prompt it
produced, precisely so a client cannot forge one — see service/events.py. This
bridge could not publish one if it tried; the service refuses the kind.
"""

from __future__ import annotations

import threading
from typing import Any

from jarvis.service.client import BrokerClient


class VoiceBridge:
    """Runs alongside a pipeline, translating both directions."""

    def __init__(self, client: BrokerClient, pipeline, *, turn_id: str | None = None,
                 gate=None):
        self.client = client
        self.pipeline = pipeline
        self.turn_id = turn_id
        self.gate = gate
        self.cross_channel_resolutions = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.wake_requests = 0
        self.ignored_wake_requests = 0

    # -- inbound ---------------------------------------------------------

    def start(self) -> None:
        self.client.subscribe()
        self._thread = threading.Thread(target=self._listen, name="voice-bridge",
                                        daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)

    def _listen(self) -> None:
        while not self._stop.is_set():
            event = self.client.next_event(timeout=0.2)
            if event is None:
                continue
            self.handle(event)

    def handle(self, event: dict[str, Any]) -> None:
        """Act on one broker event. Two kinds are actionable."""
        kind = event.get("event")

        if kind == "approval_resolved":
            # Another channel answered a question this process is still
            # speaking about. Without this the voice gate keeps listening,
            # times out, and tells the user their approval failed — after the
            # action has already run.
            if self.gate is not None and self.gate.answered_by(
                event.get("turn_id", ""), event.get("args_digest", ""),
                channel=str(event.get("channel", "unknown")),
            ):
                self.cross_channel_resolutions += 1
            return

        if kind != "wake_requested":
            return
        self.wake_requests += 1
        if not self.pipeline.trigger(str(event.get("source", "hotkey"))):
            # A press while a turn is already running. Ignored rather than
            # restarting mid-sentence.
            self.ignored_wake_requests += 1

    # -- outbound --------------------------------------------------------

    def on_transcript(self, text: str, *, final: bool, confidence: float) -> None:
        self._publish("transcript", text=text, final=final, confidence=confidence)

    def on_tool_call(self, tool: str, args: dict[str, Any], *, tier: str) -> None:
        self._publish("tool_call", tool=tool, args=args, tier=tier)

    def on_tool_result(self, tool: str, *, ok: bool, summary: str) -> None:
        self._publish("tool_result", tool=tool, ok=ok, summary=summary)

    def _publish(self, kind: str, **payload: Any) -> None:
        if self.turn_id is None:
            return
        try:
            self.client.publish(self.turn_id, kind, **payload)
        except Exception:
            # The overlay is a display. Losing an event costs a stale line on
            # screen; raising here would let a UI failure take down the voice
            # loop, which would make the renderer a dependency of the thing
            # it renders.
            pass
