"""Wake word: openWakeWord, local, ONNX.

Local and ONNX are both requirements, and both are load-bearing rather than
preferences. A cloud wake word means every sound in the room goes to someone
else's server on the chance it was a wake word — the microphone is always on,
so "always listening" would be literally true. ONNX rather than TFLite because
`onnxruntime` is the only one of the two that installs cleanly on Apple
silicon and Linux from the same wheel index, and a wake word that only builds
on the developer's laptop is a wake word that gets disabled.

## Gating, and why it is not optional

TTS output reaches the microphone. Without gating, the assistant says
"Jarvis is thinking" and immediately wakes itself — an infinite loop that is
trivially reproducible and takes about ten seconds of speaking to discover.

The gate here is hard: while playback is live, and for `GATE_TAIL_MS` after it
ends, the detector is fed silence and its internal state is cleared. Not a
threshold bump, not echo subtraction — the detector does not see the audio at
all. That costs the ability to say the wake word *over* the assistant's own
speech, which is the correct trade: barge-in handles interrupting, and it is
handled by the VAD (see vad.py), which has the reference signal available and
does not need to be as confident as a wake word does.

The tail matters because speaker output arrives at the mic later than it
leaves the sound card — buffering plus flight time — so ending the gate the
instant playback stops leaves the last word of the assistant's own sentence
audible to the detector.

## Threshold

`DEFAULT_THRESHOLD` is deliberately not the library default. A false accept
costs a spurious turn and a startled user; a false reject costs one repeat.
Those are not symmetric, so this sits high and the model is expected to be
retrained on the user's own voice if it under-triggers.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Protocol

from jarvis.voice.audio import FRAME_SAMPLES, Frame

DEFAULT_THRESHOLD = 0.6
GATE_TAIL_MS = 400
OWW_CHUNK = 1280
"""openWakeWord's expected input size. Frames are accumulated to this."""

NEAR_MISS = 0.25
"""Report scores above this that still failed to trigger.

Below it the detector is hearing noise, not an attempt; above it something
phrase-shaped was scored and only the threshold turned it down. That
distinction is the whole diagnosis — "I have to say it three times" looks
identical to a broken microphone until the scores are visible.
"""

REARM_MS = 1_500
"""Minimum gap between detections. Without it one utterance of the wake word
produces a burst of detections as the score stays above threshold."""


@dataclass(frozen=True)
class Detection:
    model: str
    score: float
    frame_index: int


class WakeDetector(Protocol):
    def push(self, frame: Frame) -> Detection | None: ...
    def gate(self, closed: bool) -> None: ...
    def reset(self) -> None: ...


class OpenWakeWord:
    """openWakeWord over onnxruntime."""

    def __init__(
        self,
        models: list[str] | None = None,
        *,
        threshold: float = DEFAULT_THRESHOLD,
        rearm_ms: int = REARM_MS,
        report=None,
        report_above: float = NEAR_MISS,
    ):
        from openwakeword.model import Model

        self.threshold = threshold
        self.peak = 0.0
        """Highest score seen. `jarvis voice` prints it on the way out, so
        a session that under-triggers ends with the number needed to fix
        it rather than an impression."""

        self.near_misses = 0
        self.report_above = report_above
        self._report = report
        # Kept for the transcript, not for the model. The preroll in
        # pipeline.py deliberately includes audio from before the detection,
        # so the wake phrase itself lands in the transcript and has to be
        # removed before the text reaches the agent. Captured here, before
        # the list below is handed over and rewritten into file paths.
        self.words = list(models or ["hey_jarvis"])
        self._rearm_s = rearm_ms / 1000.0
        self._model = Model(
            # A copy: openWakeWord rewrites this list in place, swapping the
            # names for resolved .onnx paths. A caller that kept a reference
            # to what it passed finds its wake words turned into file paths,
            # which is how `jarvis voice` came to print "say
            # /…/hey jarvis v0.1.onnx to start".
            wakeword_models=list(models or ["hey_jarvis"]),
            inference_framework="onnx"
        )
        self._buffer: list = []
        self._buffered = 0
        self._gated = False
        # Wall clock, not frame index. Frame indices restart whenever a new
        # capture source starts, and a rearm window keyed on them silently
        # suppresses every detection for the rest of the process once the
        # counter goes backwards. Found by a bench run whose second turn
        # never woke.
        self._last_detection_at = -10**9
        self._lock = threading.Lock()

    def gate(self, closed: bool) -> None:
        """Close the gate during playback. Clears state on the way in.

        Clearing matters: openWakeWord keeps a rolling feature window, so
        without a reset the partially-accumulated echo is still in the buffer
        when the gate reopens and can complete a detection after the fact.
        """
        with self._lock:
            if closed and not self._gated:
                self._model.reset()
                self._buffer.clear()
                self._buffered = 0
            self._gated = closed

    def reset(self) -> None:
        with self._lock:
            self._model.reset()
            self._buffer.clear()
            self._buffered = 0

    def push(self, frame: Frame) -> Detection | None:
        import numpy as np

        with self._lock:
            if self._gated:
                return None
            self._buffer.append(frame.samples)
            self._buffered += FRAME_SAMPLES
            if self._buffered < OWW_CHUNK:
                return None

            block = np.concatenate(self._buffer)[:OWW_CHUNK]
            leftover = np.concatenate(self._buffer)[OWW_CHUNK:]
            self._buffer = [leftover] if len(leftover) else []
            self._buffered = len(leftover)

            # openWakeWord wants int16-scaled input.
            scores = self._model.predict((block * 32767.0).astype(np.int16))

            now = time.monotonic()
            if now - self._last_detection_at < self._rearm_s:
                return None

            best = max(scores.values()) if scores else 0.0
            self.peak = max(self.peak, float(best))
            for name, score in scores.items():
                if score >= self.threshold:
                    self._last_detection_at = now
                    self._model.reset()
                    self.near_misses = 0
                    return Detection(model=name, score=float(score),
                                     frame_index=frame.index)

            # A near miss is the one thing worth reporting: it says the
            # phrase was heard and scored, and only the threshold rejected
            # it. Without this the symptom ("I say it three times") is
            # indistinguishable from a dead microphone, and the fix for
            # those two is not the same.
            if best >= self.report_above:
                self.near_misses += 1
                if self._report is not None:
                    self._report(f"wake heard at {best:.2f}, "
                                 f"threshold {self.threshold:.2f}")
            return None


class ScriptedWake:
    """Fires at chosen frame indices. For tests and for latency harnesses.

    Not a mock of openWakeWord's scoring — it is a stand-in for *detection*,
    so the pipeline's behaviour after a wake can be tested deterministically
    without depending on whether a particular model scores a particular wav
    above threshold. The real detector is tested separately against real audio.
    """

    def __init__(self, fire_at: list[int], *, model: str = "scripted"):
        self._fire_at = set(fire_at)
        self._model = model
        self._gated = False
        self.gated_frames = 0

    def gate(self, closed: bool) -> None:
        self._gated = closed

    def reset(self) -> None:
        pass

    def push(self, frame: Frame) -> Detection | None:
        if self._gated:
            self.gated_frames += 1
            return None
        if frame.index in self._fire_at:
            return Detection(model=self._model, score=1.0, frame_index=frame.index)
        return None
