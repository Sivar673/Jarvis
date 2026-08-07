"""Endpointing with silero-VAD, and the speculation that hides its cost.

Endpointing is where voice assistants lose most of their perceived speed. The
naive rule — "wait for 700ms of silence, then start working" — adds 700ms to
every single turn before any work begins, and you cannot get it back later no
matter how fast the model is. Shortening the window instead makes the
assistant interrupt people mid-sentence, which is worse than being slow.

## The trade, and how to not take it

Two thresholds instead of one:

    SPECULATE_MS    a short pause. Not evidence the user finished — just
                    evidence they might have. Start the whole downstream
                    pipeline on it: LLM, then TTS, synthesizing into a buffer.
                    Nothing is played.

    COMMIT_MS       long enough to actually believe it. Release the buffered
                    audio, which by now is already synthesized, so the user
                    hears speech within a few ms of the decision.

If speech resumes between the two, the speculation is cancelled: its tokens
are discarded, its audio is discarded, and nothing was heard. The user never
learns it happened. The cost of a wrong guess is wasted compute; the cost of
a right guess is that COMMIT_MS becomes free.

That asymmetry is the whole design. Being wrong is cheap and silent, being
right saves the entire model latency, so guess eagerly.

## What speculation must never do

Tokens can be thrown away. Side effects cannot. A speculative turn that runs
a tool has *happened* — cancelling does not un-send the email.

So `SpeculativeDispatch` releases text to TTS during speculation but holds
tool calls until commit. This is not a policy nicety; it is the thing that
makes cancellation safe, and it is asserted in the tests rather than left to
the LLM adapter's good behaviour. It also composes with the broker: a
speculative turn cannot reach `Broker.authorize` at all, so there is no
window where a cancelled utterance produced a grant.

## Why not just use the VAD's own endpointing

silero-VAD reports speech/not-speech per frame. It has no opinion about turns,
and it should not: "has this person finished their sentence" is a question
about language and pacing, not about whether the current 32ms contains voiced
audio. The hysteresis, the two thresholds, and the minimum-speech guard are
all this module's job.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from enum import Enum
from typing import Callable, Protocol

from jarvis.voice.audio import FRAME_MS, Frame

VAD_WINDOW = 512
"""silero-VAD's required frame size at 16 kHz. Frames are accumulated to it."""

SPECULATE_MS = 180
"""Short pause. Long enough to not fire between syllables, short enough that
the LLM's time-to-first-token starts during the natural gap at the end of a
sentence rather than after it."""

COMMIT_MS = 500
"""Believable end of turn. This is the number a naive implementation would
pay in full; here it is spent on work that is already done when it expires."""

MIN_SPEECH_MS = 250
"""Below this, a 'turn' is a cough. Guards against a door slam producing an
empty transcript and a confused reply."""

SPEECH_THRESHOLD = 0.5
SILENCE_THRESHOLD = 0.35
"""Hysteresis. One threshold makes the state flap on every frame near it,
and flapping cancels speculations that should have survived."""


class State(Enum):
    IDLE = "idle"
    SPEECH = "speech"
    PAUSE = "pause"
    """Speech has stopped but not for long enough to commit."""


@dataclass
class Endpoint:
    reason: str
    speech_ms: float
    frame_index: int


class VoiceActivity(Protocol):
    def probability(self, window) -> float: ...
    def reset(self) -> None: ...


class SileroVAD:
    """silero-VAD over onnxruntime.

    ONNX rather than the torch.jit model: it is ~3x faster per window on CPU
    and drops the torch import from the hot path, which matters because this
    runs on every frame of every second the microphone is open.
    """

    def __init__(self):
        from silero_vad import load_silero_vad

        self._model = load_silero_vad(onnx=True)

    def probability(self, window) -> float:
        import torch

        with torch.no_grad():
            return float(self._model(torch.from_numpy(window), 16_000).item())

    def reset(self) -> None:
        self._model.reset_states()


class ScriptedVAD:
    """Speech probability from a per-frame script. Deterministic tests."""

    def __init__(self, speech_frames: set[int] | None = None):
        self.speech_frames = speech_frames or set()
        self._calls = 0

    def probability(self, window) -> float:
        self._calls += 1
        return 1.0 if (self._calls - 1) in self.speech_frames else 0.0

    def reset(self) -> None:
        self._calls = 0


class Endpointer:
    """Per-frame state machine over VAD probabilities.

    Emits two callbacks: `on_speculate` at the short threshold and
    `on_commit` at the long one, with `on_cancel` in between if speech
    resumes. Exactly one of commit/cancel follows each speculate.
    """

    def __init__(
        self,
        vad: VoiceActivity,
        *,
        on_speculate: Callable[[Endpoint], None] | None = None,
        on_commit: Callable[[Endpoint], None] | None = None,
        on_cancel: Callable[[], None] | None = None,
        on_speech_start: Callable[[Frame], None] | None = None,
        on_speech_end: Callable[[Frame], None] | None = None,
        speculate_ms: int = SPECULATE_MS,
        commit_ms: int = COMMIT_MS,
        min_speech_ms: int = MIN_SPEECH_MS,
    ):
        self._vad = vad
        self._on_speculate = on_speculate or (lambda e: None)
        self._on_commit = on_commit or (lambda e: None)
        self._on_cancel = on_cancel or (lambda: None)
        self._on_speech_start = on_speech_start or (lambda f: None)
        self._on_speech_end = on_speech_end or (lambda f: None)
        self._speculate_ms = speculate_ms
        self._commit_ms = commit_ms
        self._min_speech_ms = min_speech_ms

        self.state = State.IDLE
        self._speech_ms = 0.0
        self._silence_ms = 0.0
        self._speculated = False
        self._pending: list = []
        self._buffered = 0

    def reset(self) -> None:
        self._vad.reset()
        self.state = State.IDLE
        self._speech_ms = 0.0
        self._silence_ms = 0.0
        self._speculated = False
        self._pending.clear()
        self._buffered = 0

    def push(self, frame: Frame) -> None:
        import numpy as np

        self._pending.append(frame.samples)
        self._buffered += len(frame.samples)
        if self._buffered < VAD_WINDOW:
            return

        joined = np.concatenate(self._pending)
        window = joined[:VAD_WINDOW].astype(np.float32)
        leftover = joined[VAD_WINDOW:]
        self._pending = [leftover] if len(leftover) else []
        self._buffered = len(leftover)

        self._advance(self._vad.probability(window), frame)

    def _advance(self, probability: float, frame: Frame) -> None:
        window_ms = VAD_WINDOW * 1000 / 16_000

        # Hysteresis: rising edge needs SPEECH_THRESHOLD, falling edge needs
        # to drop all the way to SILENCE_THRESHOLD. In between, hold.
        if probability >= SPEECH_THRESHOLD:
            voiced = True
        elif probability <= SILENCE_THRESHOLD:
            voiced = False
        else:
            voiced = self.state is State.SPEECH

        if voiced:
            if self.state is State.PAUSE and self._speculated:
                # The guess was wrong; the user was mid-sentence. Everything
                # downstream is discarded and nothing was heard.
                self._speculated = False
                self._on_cancel()
            if self.state is not State.SPEECH:
                if self.state is State.IDLE:
                    self._on_speech_start(frame)
                self.state = State.SPEECH
            self._speech_ms += window_ms
            self._silence_ms = 0.0
            return

        if self.state is State.IDLE:
            return

        self._silence_ms += window_ms
        if self.state is State.SPEECH:
            self.state = State.PAUSE
            # The instant the user stopped talking. Everything after this is
            # the system's latency; everything before it is the human's.
            self._on_speech_end(frame)

        if self._speech_ms < self._min_speech_ms:
            # Too short to be an utterance. Drop it silently rather than
            # dispatching an empty transcript at the model.
            if self._silence_ms >= self._commit_ms:
                self.reset()
            return

        endpoint = Endpoint(
            reason="", speech_ms=self._speech_ms, frame_index=frame.index
        )

        if not self._speculated and self._silence_ms >= self._speculate_ms:
            self._speculated = True
            self._on_speculate(
                Endpoint("speculative", self._speech_ms, frame.index)
            )
            return

        if self._silence_ms >= self._commit_ms:
            endpoint.reason = "committed"
            self._on_commit(endpoint)
            self.reset()


class Cancelled(Exception):
    """Raised inside a speculative worker when its generation is superseded."""


@dataclass
class Speculation:
    generation: int
    cancelled: threading.Event = field(default_factory=threading.Event)
    committed: threading.Event = field(default_factory=threading.Event)
    deferred_effects: list = field(default_factory=list)

    @property
    def live(self) -> bool:
        return not self.cancelled.is_set()

    def check(self) -> None:
        if self.cancelled.is_set():
            raise Cancelled(f"speculation {self.generation} superseded")


class SpeculativeDispatch:
    """Owns the generation counter and the side-effect hold.

    One rule, enforced here rather than in the LLM adapter: text may flow
    during speculation, side effects may not. `defer` queues an effect and
    returns immediately; the queue runs on `commit` and is dropped on
    `cancel`. A caller cannot execute a tool during speculation because the
    only path to one goes through `defer`.
    """

    def __init__(self):
        self._generation = 0
        self._current: Speculation | None = None
        self._lock = threading.Lock()

    @property
    def current(self) -> Speculation | None:
        return self._current

    def begin(self) -> Speculation:
        with self._lock:
            if self._current is not None and self._current.live:
                self._current.cancelled.set()
            self._generation += 1
            self._current = Speculation(generation=self._generation)
            return self._current

    def cancel(self) -> int:
        """Discard the in-flight speculation. Returns how many effects were
        thrown away — non-zero means something tried to act speculatively."""
        with self._lock:
            spec = self._current
            self._current = None
        if spec is None:
            return 0
        spec.cancelled.set()
        dropped = len(spec.deferred_effects)
        spec.deferred_effects.clear()
        return dropped

    def commit(self) -> list:
        """Confirm the speculation and hand back its deferred effects."""
        with self._lock:
            spec = self._current
            self._current = None
        if spec is None or not spec.live:
            return []
        spec.committed.set()
        effects, spec.deferred_effects = list(spec.deferred_effects), []
        return effects

    def defer(self, spec: Speculation, effect) -> None:
        """The only way to schedule a side effect from speculative code."""
        spec.check()
        spec.deferred_effects.append(effect)
