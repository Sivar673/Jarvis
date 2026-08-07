"""Latency instrumentation. Named spans, printed every turn in dev.

The target is wake-to-first-audio under 800ms, and the only way to know which
stage is eating it is to measure each one separately. Guessing is specifically
what this module exists to prevent — the intuition that "whisper is the slow
part" is often wrong, and the answer changes with model size, device, and
whether the first call paid a lazy-load cost.

## What a span measures

Wall clock, monotonic, from `enter` to `exit`. Not CPU time: the user
experiences wall clock, and a stage blocked on a model load or a network
round-trip is slow in exactly the way that matters.

Spans nest. `stt` contains `stt.first_partial` and `stt.final`; the parent's
duration is not the sum of its children because the gaps between children are
real time too, and hiding them would make the breakdown lie.

## The one number that matters

`wake_to_first_audio` is a *derived* span, not a measured one: it runs from
the wake-word detection to the first byte handed to the speaker. It crosses
stage boundaries and overlaps several of them, because the whole point of the
design is that stages overlap — TTS starts before the LLM has finished, and
the LLM starts before STT has finalized. A pipeline where the stages summed
to the total would be a pipeline with no streaming in it.

That is why `report()` prints both the span tree and the critical path, and
why they do not add up. If they ever do, something stopped overlapping.
"""

from __future__ import annotations

import contextlib
import os
import threading
import time
from dataclasses import dataclass, field
from typing import Iterator

_DEV = os.environ.get("JARVIS_DEV", "").lower() not in ("", "0", "false", "no")

CANONICAL = (
    ("wake", "speech_start"),
    ("speech_start", "speech_end"),
    ("speech_end", "speculate"),
    ("speculate", "stt_done"),
    ("stt_done", "first_token"),
    ("first_token", "first_tts_chunk"),
    ("first_tts_chunk", "first_audio_out"),
)
"""Stage boundaries, in fixed order. See TurnTimer.critical_path."""


@dataclass
class Span:
    name: str
    started_at: float
    ended_at: float | None = None
    children: list["Span"] = field(default_factory=list)
    detail: str = ""

    @property
    def ms(self) -> float:
        end = self.ended_at if self.ended_at is not None else time.monotonic()
        return (end - self.started_at) * 1000.0

    @property
    def open(self) -> bool:
        return self.ended_at is None


class TurnTimer:
    """Spans for one voice turn. Cheap enough to leave on in production.

    Thread-safe because the pipeline runs stages on separate threads — audio
    capture, inference and playback each have their own — and a span opened on
    one is frequently closed on another.
    """

    def __init__(self, turn_id: str, *, clock=time.monotonic):
        self.turn_id = turn_id
        self._clock = clock
        self._lock = threading.Lock()
        self._roots: list[Span] = []
        self._stack: list[Span] = []
        self._marks: dict[str, float] = {}
        self.started_at = clock()

    @contextlib.contextmanager
    def span(self, name: str, detail: str = "") -> Iterator[Span]:
        span = self.begin(name, detail)
        try:
            yield span
        finally:
            self.end(span)

    def begin(self, name: str, detail: str = "") -> Span:
        with self._lock:
            span = Span(name=name, started_at=self._clock(), detail=detail)
            if self._stack:
                self._stack[-1].children.append(span)
            else:
                self._roots.append(span)
            self._stack.append(span)
            return span

    def end(self, span: Span) -> None:
        with self._lock:
            span.ended_at = self._clock()
            # Pop by identity rather than assuming LIFO. Stages overlap by
            # design, so a strict stack discipline would be wrong: the LLM
            # span is still open when the TTS span starts.
            if span in self._stack:
                self._stack.remove(span)

    def mark(self, name: str, *, last: bool = False) -> float:
        """Record an instant, not an interval. Used for the critical path.

        Marks are what the totals are computed from, because the events they
        span belong to different stages running concurrently.

        `last=True` keeps the most recent occurrence instead of the first.
        That is not a style choice — `speech_end` fires on every pause,
        including the one between "Hey Jarvis" and the actual question, and
        keeping the first turned a mid-sentence breath into a 2-second
        "system latency" outlier. First-wins is right for `wake` and
        `first_audio_out`; last-wins is right for anything that can recur
        within a turn.
        """
        with self._lock:
            now = self._clock()
            if last:
                self._marks[name] = now
            else:
                self._marks.setdefault(name, now)
            return now

    def since(self, mark: str) -> float | None:
        with self._lock:
            at = self._marks.get(mark)
            return None if at is None else (self._clock() - at) * 1000.0

    def between(self, first: str, second: str) -> float | None:
        with self._lock:
            a, b = self._marks.get(first), self._marks.get(second)
            return None if a is None or b is None else (b - a) * 1000.0

    # -- reporting -------------------------------------------------------

    @property
    def wake_to_first_audio_ms(self) -> float | None:
        """The number as literally specified. Read `response_ms` too.

        This interval contains the user's own utterance, so it is bounded
        below by however long they spoke. A three-second question cannot
        produce a sub-800ms wake-to-audio no matter how fast the system is.
        It is reported because it was asked for, and paired with `response_ms`
        because that is the one describing the system rather than the human.
        """
        return self.between("wake", "first_audio_out")

    @property
    def response_ms(self) -> float | None:
        """End of the user's speech to the first sample out.

        The responsiveness number: everything before `speech_end` is the human
        talking, everything after is the system working. This is what a
        listener perceives as "how fast it is", and the only one of the two
        that a latency budget can meaningfully constrain.
        """
        return self.between("speech_end", "first_audio_out")

    def critical_path(self) -> list[tuple[str, float]]:
        """The canonical stage boundaries, in fixed order.

        Fixed rather than derived from whichever marks happen to exist. An
        earlier version sorted the marks by time and paired consecutive ones,
        which produced *different labels on different turns* — a turn where
        the first partial landed before speech started reported
        `wake → first_partial`, the next reported `wake → speech_start`, and
        the aggregate then averaged two different intervals under one heading.
        A comparison table has to compare the same thing every time.
        """
        out: list[tuple[str, float]] = []
        for first, second in CANONICAL:
            gap = self.between(first, second)
            if gap is not None:
                out.append((f"{first} → {second}", gap))
        return out

    def report(self) -> str:
        lines = [f"── turn {self.turn_id} ─────────────────────────────"]

        response = self.response_ms
        if response is not None:
            verdict = "OK" if response < 800 else "OVER"
            lines.append(
                f"  speech end → audio   {response:7.1f} ms   [{verdict} / 800]"
            )
        total = self.wake_to_first_audio_ms
        if total is not None:
            lines.append(
                f"  wake → first audio   {total:7.1f} ms   (includes the "
                f"user's utterance)"
            )
        lines.append("")

        lines.append("  stage boundaries (partition of wake → audio):")
        for label, ms in self.critical_path():
            lines.append(f"    {label:<34} {ms:7.1f} ms")

        if self._roots:
            lines.append("")
            lines.append("  stages (overlapping; does NOT sum to the total):")
            for root in self._roots:
                _render(root, lines, depth=2)
        return "\n".join(lines)

    def dump(self) -> None:
        """Print the breakdown. No-op unless JARVIS_DEV is set."""
        if _DEV:
            # stderr, never stdout: on an MCP stdio server stdout is the
            # protocol channel. See servers/stdio.py.
            import sys
            print(self.report(), file=sys.stderr, flush=True)


def _render(span: Span, lines: list[str], depth: int) -> None:
    pad = "  " * depth
    flag = " (still open)" if span.open else ""
    detail = f"  {span.detail}" if span.detail else ""
    lines.append(f"{pad}{span.name:<{34 - len(pad) + 2}} {span.ms:7.1f} ms{flag}{detail}")
    for child in span.children:
        _render(child, lines, depth + 1)


class Aggregate:
    """Percentiles across turns. A single turn's number is not a latency.

    p50 tells you what it feels like; p95 tells you what people complain
    about. The spec's 800ms is quoted here against p95, not the best run —
    reporting a best-case number for a latency target is how a target gets
    met on paper and missed in the room.
    """

    def __init__(self) -> None:
        self._by_stage: dict[str, list[float]] = {}

    def add(self, timer: TurnTimer) -> None:
        for label, ms in timer.critical_path():
            self._by_stage.setdefault(label, []).append(ms)
        total = timer.wake_to_first_audio_ms
        if total is not None:
            self._by_stage.setdefault("TOTAL wake→audio", []).append(total)
        response = timer.response_ms
        if response is not None:
            self._by_stage.setdefault("TOTAL speech_end→audio", []).append(response)

    def report(self) -> str:
        lines = [f"{'stage':<38}{'n':>4}{'p50':>9}{'p95':>9}{'max':>9}"]
        for stage, samples in sorted(
            self._by_stage.items(), key=lambda kv: -_pct(kv[1], 50)
        ):
            lines.append(
                f"{stage:<38}{len(samples):>4}"
                f"{_pct(samples, 50):>9.1f}{_pct(samples, 95):>9.1f}"
                f"{max(samples):>9.1f}"
            )
        return "\n".join(lines)

    def dominant_stage(self) -> tuple[str, float] | None:
        """Which stage actually costs the most, by p95.

        Exists so the answer to "which stage dominates" is read off a
        measurement rather than asserted.
        """
        # `speech_start → speech_end` is the human talking. It is the largest
        # interval in every turn and it is not a stage — reporting it as the
        # dominant one answers "who talks longest", not "what is slow".
        candidates = {
            k: _pct(v, 95) for k, v in self._by_stage.items()
            if not k.startswith("TOTAL") and k != "speech_start → speech_end"
        }
        if not candidates:
            return None
        name = max(candidates, key=lambda k: candidates[k])
        return name, candidates[name]


def _pct(samples: list[float], pct: float) -> float:
    if not samples:
        return 0.0
    ordered = sorted(samples)
    index = min(len(ordered) - 1, int(round((pct / 100.0) * (len(ordered) - 1))))
    return ordered[index]
