"""The voice loop: wake → STT → LLM → TTS, overlapped end to end.

Stages overlap by design. At the moment audio first reaches the speaker, STT
has finalized, the LLM is still generating, and TTS is synthesizing sentence
two. A pipeline whose stage timings *summed* to the total would be one with
no streaming in it — which is why `spans.py` reports the critical path and the
stage tree separately and warns that they do not add up.

## The sequence

    wake             openWakeWord fires. The ring buffer already holds
                     PREROLL_MS of audio from before this instant, because the
                     user started talking before the detector decided.

    listen           Frames fan out to the VAD and to a partial transcriber.
                     Partials are for the endpointer and the UI; they never
                     reach a tool.

    speculate        A short pause. STT finalizes, the LLM starts, TTS starts
                     synthesizing into a buffer. Nothing is played and no side
                     effect runs. If the user resumes, all of it is discarded
                     and they never learn it happened.

    commit           A long enough pause. The buffered audio is already
                     synthesized, so playback starts immediately and the
                     commit threshold costs nothing.

    speak            Wake detector gated; barge-in VAD live. The user can cut
                     in at any point.

## The one invariant worth stating twice

A speculation may produce tokens and audio. It may not produce side effects.
`SpeculativeDispatch.defer` is the only route to one, and the queue is
executed on commit and dropped on cancel — so a cancelled utterance can never
have called a tool, and therefore can never have reached `Broker.authorize`.
Without that, "cancel if the user continues" would be a lie: you cannot
un-send an email because someone kept talking.
"""

from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass, field
from typing import Callable, Iterator, Protocol

from jarvis.voice.audio import (
    PREROLL_MS,
    Frame,
    RingBuffer,
    Tee,
    concat,
)
from jarvis.voice.playback import BargeInDetector, Player, PlaybackState
from jarvis.voice.spans import Aggregate, TurnTimer
from jarvis.voice.stt import PartialStream, Transcript
from jarvis.voice.tts import StreamingTTS
from jarvis.voice.vad import Endpointer, SpeculativeDispatch


class Responder(Protocol):
    """The LLM. Yields tokens; may raise Cancelled when superseded."""

    def respond(self, transcript: Transcript, cancel: threading.Event) -> Iterator[str]: ...


@dataclass
class TurnResult:
    turn_id: str
    transcript: Transcript | None = None
    spoken: str = ""
    interrupted: bool = False
    cancelled_speculations: int = 0
    timer: TurnTimer | None = None
    effects_run: list = field(default_factory=list)


class VoicePipeline:
    def __init__(
        self,
        *,
        wake,
        vad,
        barge_vad,
        transcriber,
        responder: Responder,
        tts: StreamingTTS,
        speaker,
        on_turn: Callable[[TurnResult], None] | None = None,
        partial_interval_ms: int = 400,
    ):
        self._wake = wake
        self._transcriber = transcriber
        self._responder = responder
        self._tts = tts
        self._on_turn = on_turn or (lambda r: None)

        self.ring = RingBuffer()
        self.state = PlaybackState()
        self.dispatch = SpeculativeDispatch()
        self.aggregate = Aggregate()

        self.player = Player(speaker, gate=self._wake.gate, state=self.state)
        self.barge = BargeInDetector(
            barge_vad, self.state, on_barge_in=self.player.interrupt
        )
        self._partials = PartialStream(transcriber, interval_ms=partial_interval_ms)

        self._endpointer = Endpointer(
            vad,
            on_speculate=self._on_speculate,
            on_commit=self._on_commit,
            on_cancel=self._on_cancel,
            on_speech_start=self._on_speech_start,
            on_speech_end=self._on_speech_end,
        )

        self._listening = False
        self._wake_position = 0
        self._timer: TurnTimer | None = None
        self._result: TurnResult | None = None
        self._speculation_thread: threading.Thread | None = None
        self._buffered_audio: list = []
        self._audio_ready = threading.Event()
        self._lock = threading.RLock()
        self.results: list[TurnResult] = []

    # -- frame path ------------------------------------------------------

    def push(self, frame: Frame) -> None:
        """Every captured frame goes here. Called on the capture thread."""
        position = self.ring.append(frame)
        self.barge.push(frame)

        if not self._listening:
            detection = self._wake.push(frame)
            if detection is not None:
                self._begin_turn(position)
            return

        self._endpointer.push(frame)
        self._maybe_partial(frame)

    def _begin_turn(self, position: int) -> None:
        with self._lock:
            self._listening = True
            self._wake_position = position
            turn_id = uuid.uuid4().hex[:8]
            self._timer = TurnTimer(turn_id)
            self._timer.mark("wake")
            self._result = TurnResult(turn_id=turn_id, timer=self._timer)
            self._partials.reset()
            self._endpointer.reset()
            self._buffered_audio = []
            self._audio_ready.clear()

    def _on_speech_start(self, frame: Frame) -> None:
        if self._timer:
            self._timer.mark("speech_start")

    def _on_speech_end(self, frame: Frame) -> None:
        if self._timer:
            self._timer.mark("speech_end", last=True)

    def _maybe_partial(self, frame: Frame) -> None:
        """Dispatch a partial. Must not block — see stt.PartialStream."""
        self._partials.maybe_update(
            self._utterance_frames(),
            now_ms=frame.start_ms,
            on_result=self._on_partial,
        )

    def _on_partial(self, transcript: Transcript) -> None:
        if self._timer:
            self._timer.mark("first_partial")

    def _utterance_frames(self) -> list[Frame]:
        """Audio since the wake word, minus the preroll — see audio.py."""
        from jarvis.voice.audio import FRAME_MS

        start = max(0, self._wake_position - PREROLL_MS // FRAME_MS)
        return self.ring.since(start)

    # -- speculation -----------------------------------------------------

    def _on_speculate(self, endpoint) -> None:
        """Short pause. Run the whole downstream pipeline into a buffer."""
        if self._timer:
            self._timer.mark("speculate", last=True)
        spec = self.dispatch.begin()
        frames = self._utterance_frames()

        def work() -> None:
            timer = self._timer
            try:
                with timer.span("stt.final"):
                    transcript = self._transcriber.transcribe(concat(frames), final=True)
                if spec.cancelled.is_set() or transcript.empty:
                    return
                timer.mark("stt_done")
                with self._lock:
                    if self._result is not None:
                        self._result.transcript = transcript

                tokens = self._responder.respond(transcript, spec.cancelled)
                first_token_seen = False
                buffered: list = []

                with timer.span("llm+tts"):
                    for chunk in self._tts.stream(
                        _mark_first(tokens, timer, "first_token"), cancel=spec.cancelled
                    ):
                        if spec.cancelled.is_set():
                            return
                        if not first_token_seen:
                            first_token_seen = True
                            timer.mark("first_tts_chunk")
                        buffered.append(chunk)
                        with self._lock:
                            self._buffered_audio = list(buffered)
                        self._audio_ready.set()
            except Exception:
                # A failed speculation is silent by construction: nothing was
                # played, so there is nothing for the user to notice. It is
                # not swallowed for the developer — the span tree shows the
                # stage that never closed.
                return

        thread = threading.Thread(target=work, name="speculation", daemon=True)
        self._speculation_thread = thread
        thread.start()

    def _on_cancel(self) -> None:
        """The user kept talking. Throw everything away, silently."""
        dropped = self.dispatch.cancel()
        with self._lock:
            self._buffered_audio = []
            self._audio_ready.clear()
            if self._result is not None:
                self._result.cancelled_speculations += 1
        if self._timer:
            self._timer.mark("cancelled")
        assert dropped == 0, (
            "a speculation queued a side effect; effects must be deferred to "
            "commit, never executed speculatively"
        )

    def _on_commit(self, endpoint) -> None:
        if self._timer:
            self._timer.mark("commit")
        effects = self.dispatch.commit()
        threading.Thread(
            target=self._speak, args=(effects,), name="speak", daemon=True
        ).start()

    def _speak(self, effects: list) -> None:
        timer = self._timer
        result = self._result

        for effect in effects:
            # Deferred side effects run here and only here, after the
            # endpoint is confirmed. This is the join between the voice
            # pipeline and the permission layer.
            effect()
            if result is not None:
                result.effects_run.append(effect)

        # The audio is usually already synthesized; this wait is normally
        # a no-op, which is the entire point of speculating.
        self._audio_ready.wait(timeout=10.0)
        with self._lock:
            chunks = list(self._buffered_audio)

        def first_audio() -> None:
            if timer:
                timer.mark("first_audio_out")

        completed = self.player.play(chunks, on_first_audio=first_audio)

        with self._lock:
            if result is not None:
                result.interrupted = not completed
                result.spoken = " ".join(c.text for c in chunks)
                self.results.append(result)
                self.aggregate.add(timer) if timer else None
                self._on_turn(result)
            self._listening = False
            self._result = None
        if timer:
            timer.dump()

    # -- driving ---------------------------------------------------------

    def run(self, source) -> None:
        tee = Tee(source)
        tee.subscribe(self.push)
        tee.pump()

    def wait_idle(self, timeout: float = 10.0) -> bool:
        import time

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not self._listening and self._speculation_thread is not None:
                if not self._speculation_thread.is_alive():
                    return True
            time.sleep(0.005)
        return False


def _mark_first(tokens: Iterator[str], timer: TurnTimer | None, mark: str
                ) -> Iterator[str]:
    seen = False
    for token in tokens:
        if not seen and timer is not None:
            timer.mark(mark)
            seen = True
        yield token
