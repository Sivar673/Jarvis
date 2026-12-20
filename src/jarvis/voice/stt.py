"""Speech to text: faster-whisper, with streaming partials.

Whisper is not a streaming model. It consumes a window of audio and produces
a transcript of all of it; there is no incremental decode to subscribe to. The
"streaming partials" everyone builds on top of it are the same trick: run the
model repeatedly on a growing buffer and treat each run's output as a partial.

That is what this does, and the cost is explicit rather than hidden. Each
partial re-transcribes the whole utterance so far, so a 4-second utterance
re-partialed every 400ms does ~10 transcriptions of average length 2s. On
`tiny.en` that is affordable. On `small` it is not, which is why the partial
model and the final model are separate settings:

    partials   tiny.en, int8, greedy. Wrong often, fast always. Its output is
               never spoken and never sent to a tool — it exists so the
               endpointer can start speculating and so a UI can show text.

    final      whatever accuracy you want. Runs once, on commit, on the whole
               utterance. This is the transcript that reaches the model.

Using the partial as the final would save one transcription and cost accuracy
on exactly the input that matters. Don't.

## Preroll

The transcriber is handed audio starting `PREROLL_MS` *before* the wake word
fired, because people start the command while the detector is still deciding.
Without it "Jarvis, what's the weather" transcribes as "the weather" often
enough to be the single most common complaint about a home assistant.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Protocol

from jarvis.voice.audio import SAMPLE_RATE, concat


NO_SPEECH_CEILING = 0.6
"""Above this, treat the transcript as silence whatever it says.

Real speech measured 0.013–0.095 on this machine, so this leaves a wide
margin. Whisper does not return nothing for silence; it returns an
invention, and the probability is the only signal that distinguishes them.
"""


@dataclass(frozen=True)
class Transcript:
    text: str
    is_final: bool
    confidence: float
    """Mean per-token probability, 0..1. Used by the approval gate in
    approvals.py — a confirm-tier action never rides on a low-confidence
    transcript. See voice/approvals.py."""

    audio_ms: float = 0.0
    no_speech_prob: float = 0.0

    @property
    def empty(self) -> bool:
        """Whether this is worth treating as something the user said.

        Whitespace was the only test, which let two kinds of Whisper
        hallucination through as real turns. Whisper invents text on
        near-silence rather than returning nothing: a run of punctuation
        ("Hey Jarvis. . . . . . . ."), or a fluent sentence that was never
        spoken. Both arrived as questions and both got answered.

        `no_speech_prob` was already being computed on every transcript and
        never consulted. Measured on real speech it sits at 0.01–0.10, so a
        ceiling well above that rejects silence without touching anything
        genuinely said.

        This does not catch a confident hallucination — one scored as real
        speech is indistinguishable from real speech here, and belongs to
        whatever reads the text, not to this property.
        """
        if self.no_speech_prob >= NO_SPEECH_CEILING:
            return True
        return not any(c.isalnum() for c in self.text)


class Transcriber(Protocol):
    def transcribe(self, samples, *, final: bool) -> Transcript: ...


class FasterWhisper:
    """faster-whisper (CTranslate2) with separate partial and final models."""

    def __init__(
        self,
        partial_model: str = "tiny.en",
        final_model: str | None = "base.en",
        *,
        device: str = "cpu",
        compute_type: str = "int8",
    ):
        from faster_whisper import WhisperModel

        self._partial = WhisperModel(partial_model, device=device,
                                     compute_type=compute_type)
        self._final = (
            WhisperModel(final_model, device=device, compute_type=compute_type)
            if final_model and final_model != partial_model
            else self._partial
        )
        self._lock = threading.Lock()
        self.warm()

    def warm(self) -> None:
        """Force both models to allocate and JIT on a throwaway buffer.

        Measured, not assumed: the first call to a cold CTranslate2 model
        costs hundreds of ms more than the second. Paying that at startup
        rather than on the user's first sentence is the difference between
        "slow assistant" and "slow first turn".
        """
        import numpy as np

        silence = np.zeros(SAMPLE_RATE // 2, dtype=np.float32)
        for model in {id(self._partial): self._partial, id(self._final): self._final}.values():
            list(model.transcribe(silence, beam_size=1)[0])

    def transcribe(self, samples, *, final: bool) -> Transcript:
        model = self._final if final else self._partial
        with self._lock:
            segments, info = model.transcribe(
                samples,
                language="en",
                # Greedy for partials: beam search buys accuracy the partial
                # is not allowed to spend anyway, since it never reaches a
                # tool. The final gets a beam.
                beam_size=5 if final else 1,
                vad_filter=False,  # endpointing is vad.py's job, not whisper's
                condition_on_previous_text=False,
            )
            collected = list(segments)

        text = "".join(seg.text for seg in collected).strip()
        if collected:
            import math

            confidence = sum(
                math.exp(seg.avg_logprob) for seg in collected
            ) / len(collected)
            no_speech = sum(seg.no_speech_prob for seg in collected) / len(collected)
        else:
            confidence, no_speech = 0.0, 1.0

        return Transcript(
            text=text,
            is_final=final,
            confidence=float(min(1.0, max(0.0, confidence))),
            audio_ms=len(samples) * 1000.0 / SAMPLE_RATE,
            no_speech_prob=float(no_speech),
        )


class ScriptedSTT:
    """Returns a fixed transcript. For pipeline tests, not accuracy tests."""

    def __init__(self, text: str = "what is the weather", confidence: float = 0.95):
        self.text = text
        self.confidence = confidence
        self.calls: list[bool] = []

    def transcribe(self, samples, *, final: bool) -> Transcript:
        self.calls.append(final)
        return Transcript(
            text=self.text, is_final=final, confidence=self.confidence,
            audio_ms=len(samples) * 1000.0 / SAMPLE_RATE,
        )


class PartialStream:
    """Re-transcribes a growing buffer on an interval, off the capture thread.

    Owns the "how often" decision so the pipeline does not have to: too
    frequent and the CPU is saturated re-doing work, too rare and the
    endpointer has nothing recent to speculate on.

    ## Never on the capture thread

    The first version of this called `transcribe` inline. It worked, and it
    was wrong in a way that took a trace to see: a partial on `tiny.en` takes
    ~200ms, so every 400ms the audio callback stopped consuming frames for a
    fifth of a second. Consequences, in increasing order of how long they take
    to diagnose:

      - Every latency measurement downstream was distorted, because several
        frames' worth of VAD state advanced in one burst when the call
        returned. The measured gap between end-of-speech and speculation was
        1ms instead of the 160ms it actually is — the instrumentation was
        flattering the system by hiding a stall inside a single instant.
      - On a live microphone it drops input. PortAudio's buffer is finite and
        a consumer that stops for 200ms overruns it, which is heard as
        clipped syllables and looks like a bad wake word.

    So a partial runs on a worker, at most one at a time, and a request that
    arrives while one is in flight is dropped rather than queued. Queueing
    would build a backlog of transcriptions of stale audio, which is worse
    than skipping: the point of a partial is that it is recent.
    """

    def __init__(self, transcriber: Transcriber, *, interval_ms: int = 400):
        self._transcriber = transcriber
        self._interval_ms = interval_ms
        self._last_at_ms = -10**9
        self._busy = threading.Event()
        self._lock = threading.Lock()
        self.latest: Transcript | None = None
        self.skipped = 0
        self.completed = 0

    def maybe_update(self, frames, *, now_ms: float,
                     on_result=None) -> bool:
        """Maybe start a partial. Returns True if one was dispatched.

        Never blocks. The result arrives via `on_result` and on `self.latest`.
        """
        if now_ms - self._last_at_ms < self._interval_ms or not frames:
            return False
        if self._busy.is_set():
            self.skipped += 1
            return False

        self._last_at_ms = now_ms
        self._busy.set()
        samples = concat(frames)

        def work() -> None:
            try:
                result = self._transcriber.transcribe(samples, final=False)
                with self._lock:
                    self.latest = result
                    self.completed += 1
                if on_result is not None:
                    on_result(result)
            except Exception:
                pass  # a lost partial is not worth failing a turn over
            finally:
                self._busy.clear()

        threading.Thread(target=work, name="stt-partial", daemon=True).start()
        return True

    def reset(self) -> None:
        self._last_at_ms = -10**9
        with self._lock:
            self.latest = None
