"""Server-pushed events. What the overlay renders, and nothing else.

The Step 1 protocol is request/response, which is all an executor needs. An
overlay needs the opposite direction: it shows a live transcript, tool calls
as they run, pending approvals, and a running cost, none of which it asks for.
So a connection can become a subscriber and receive frames it did not request.

## The rule that shapes this file

**Every field an approval dialog renders originates on the broker.**

That is the Phase 3 Step 4 constraint and it is enforced here rather than in
the overlay, because an overlay is a rendering surface and rendering surfaces
get rewritten. If the model could contribute to what the dialog *says*, it
could describe one action and request another — ask to send mail to Alice in
the prose and to Mallory in the arguments.

Concretely:

  `ApprovalPending` carries a `PromptWire` the broker built from its own
  `ApprovalPrompt`, and nothing else. There is no `title`, no `description`,
  no `summary`, no `message` — no field a model could fill in with prose that
  a dialog would then display as if the system had said it.

The argument *values* are model-influenced, and they must be: they are the
action. `mail.send(to="mallory@evil")` has to render that address or the
dialog is worthless. What must not happen is a value escaping its slot — so
values are rendered as text, never as markup, and the overlay is tested for
that by static check rather than by asking its author to remember.

## What is not here

No event carries a handle. Handles are capabilities and the overlay has no
business holding one; it approves by digest and the broker looks up its own
prompt. See `server._rpc_approve`.
"""

from __future__ import annotations

import enum
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from jarvis.service.protocol import PromptWire


class EventKind(enum.Enum):
    WAKE_REQUESTED = "wake_requested"
    """Someone asked the assistant to start listening.

    Published by the overlay when the global hotkey fires. The voice process
    subscribes and treats it exactly as it treats a wake-word detection —
    same code path, different ingress. Deliberately *not* broker-originated:
    it authorizes nothing, it only asks a microphone to open, and the turn it
    leads to goes through the same checks as any other."""

    TURN_STARTED = "turn_started"
    TRANSCRIPT = "transcript"
    TOOL_CALL = "tool_call"
    TOOL_RESULT = "tool_result"
    APPROVAL_PENDING = "approval_pending"
    APPROVAL_RESOLVED = "approval_resolved"
    COST = "cost"
    TURN_FINISHED = "turn_finished"
    HALTED = "halted"


@dataclass(frozen=True)
class Event:
    kind: EventKind
    turn_id: str
    at: float = field(default_factory=time.time)
    payload: dict[str, Any] = field(default_factory=dict)

    def to_wire(self) -> dict[str, Any]:
        return {"event": self.kind.value, "turn_id": self.turn_id,
                "at": self.at, **self.payload}


def wake_requested(source: str) -> Event:
    return Event(EventKind.WAKE_REQUESTED, turn_id="", payload={"source": source})


def turn_started(turn_id: str, *, user_present: bool, trigger: str) -> Event:
    return Event(EventKind.TURN_STARTED, turn_id,
                 payload={"user_present": user_present, "trigger": trigger})


def transcript(turn_id: str, text: str, *, final: bool, confidence: float) -> Event:
    return Event(EventKind.TRANSCRIPT, turn_id,
                 payload={"text": text, "final": final, "confidence": confidence})


def tool_call(turn_id: str, tool: str, args: dict[str, Any], *, tier: str) -> Event:
    return Event(EventKind.TOOL_CALL, turn_id,
                 payload={"tool": tool, "args": args, "tier": tier})


def tool_result(turn_id: str, tool: str, *, ok: bool, summary: str) -> Event:
    return Event(EventKind.TOOL_RESULT, turn_id,
                 payload={"tool": tool, "ok": ok, "summary": summary})


def approval_pending(turn_id: str, prompt: PromptWire) -> Event:
    """The only event an approval dialog may render from.

    `prompt` is built by the broker from its own `ApprovalPrompt`. Note the
    payload has exactly one key: there is nowhere for a model-authored string
    to ride along and be mistaken for something the system said.
    """
    return Event(EventKind.APPROVAL_PENDING, turn_id,
                 payload={"prompt": prompt.to_wire()})


def approval_resolved(turn_id: str, args_digest: str, *, outcome: str,
                      channel: str) -> Event:
    return Event(EventKind.APPROVAL_RESOLVED, turn_id,
                 payload={"args_digest": args_digest, "outcome": outcome,
                          "channel": channel})


def turn_finished(turn_id: str, *, reason: str) -> Event:
    return Event(EventKind.TURN_FINISHED, turn_id, payload={"reason": reason})


def halted(turn_id: str, reason: str) -> Event:
    return Event(EventKind.HALTED, turn_id, payload={"reason": reason})


# -- cost ----------------------------------------------------------------


@dataclass
class Usage:
    """Tokens for one turn. Reported by the responder, not guessed here."""

    input_tokens: int = 0
    output_tokens: int = 0
    cached_input_tokens: int = 0


@dataclass(frozen=True)
class Pricing:
    """Dollars per million tokens.

    Defaults are zero on purpose. A cost display that silently invents a
    number is worse than one that shows nothing: the user would trust it. The
    host sets real rates for whatever model it actually calls.
    """

    input_per_mtok: float = 0.0
    output_per_mtok: float = 0.0
    cached_input_per_mtok: float = 0.0

    def cost(self, usage: Usage) -> float:
        return (
            usage.input_tokens * self.input_per_mtok
            + usage.output_tokens * self.output_per_mtok
            + usage.cached_input_tokens * self.cached_input_per_mtok
        ) / 1_000_000


class CostTracker:
    """Running cost per turn, and for the session.

    Lives on the broker service rather than in the overlay for the same reason
    everything else does: two clients would otherwise each show their own
    partial total and neither would be right.
    """

    def __init__(self, pricing: Pricing | None = None):
        self.pricing = pricing or Pricing()
        self._by_turn: dict[str, Usage] = {}
        self._lock = threading.Lock()

    def add(self, turn_id: str, usage: Usage) -> tuple[Usage, float]:
        with self._lock:
            total = self._by_turn.setdefault(turn_id, Usage())
            total.input_tokens += usage.input_tokens
            total.output_tokens += usage.output_tokens
            total.cached_input_tokens += usage.cached_input_tokens
            return total, self.pricing.cost(total)

    def turn_total(self, turn_id: str) -> tuple[Usage, float]:
        with self._lock:
            usage = self._by_turn.get(turn_id, Usage())
            return usage, self.pricing.cost(usage)

    def session_total(self) -> float:
        with self._lock:
            return sum(self.pricing.cost(u) for u in self._by_turn.values())

    def forget(self, turn_id: str) -> None:
        with self._lock:
            self._by_turn.pop(turn_id, None)


def cost_event(turn_id: str, usage: Usage, dollars: float,
               session_dollars: float) -> Event:
    return Event(EventKind.COST, turn_id, payload={
        "input_tokens": usage.input_tokens,
        "output_tokens": usage.output_tokens,
        "cached_input_tokens": usage.cached_input_tokens,
        "turn_dollars": round(dollars, 6),
        "session_dollars": round(session_dollars, 6),
    })


# -- delivery ------------------------------------------------------------


class EventBus:
    """Fan events out to subscribed connections.

    A slow or dead subscriber must not stall the broker. Delivery is
    best-effort per subscriber and a failing one is dropped — the alternative
    is an overlay that stops reading and takes authorization down with it,
    which would make the UI a dependency of the security path.
    """

    def __init__(self) -> None:
        self._subscribers: dict[int, Callable[[Event], None]] = {}
        self._lock = threading.Lock()
        self.dropped = 0

    def subscribe(self, connection_id: int, sink: Callable[[Event], None]) -> None:
        with self._lock:
            self._subscribers[connection_id] = sink

    def unsubscribe(self, connection_id: int) -> None:
        with self._lock:
            self._subscribers.pop(connection_id, None)

    def publish(self, event: Event) -> int:
        with self._lock:
            targets = list(self._subscribers.items())
        delivered = 0
        for connection_id, sink in targets:
            try:
                sink(event)
                delivered += 1
            except Exception:  # noqa: BLE001 - see docstring
                self.dropped += 1
                self.unsubscribe(connection_id)
        return delivered

    def __len__(self) -> int:
        with self._lock:
            return len(self._subscribers)
