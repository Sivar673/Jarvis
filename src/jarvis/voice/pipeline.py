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

import enum
import queue
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field, replace
from typing import Callable, Iterator, Protocol

from jarvis.voice.audio import (
    PREROLL_MS,
    Frame,
    RingBuffer,
    Tee,
    concat,
)
from jarvis.voice.approvals import Outcome, Utterance, VoiceApprovalGate
from jarvis.voice.playback import BargeInDetector, Player, PlaybackState
from jarvis.voice.spans import Aggregate, TurnTimer
from jarvis.voice.stt import PartialStream, Transcript
from jarvis.voice.tts import StreamingTTS
from jarvis.voice.vad import (
    SPEECH_THRESHOLD,
    VAD_WINDOW,
    Endpointer,
    SpeculativeDispatch,
)


class State(enum.Enum):
    """Where the pipeline's attention is. Determines where frames go.

    The state exists because Phase 2 had exactly one listening mode and an
    approval needs a second one. During `AWAITING_APPROVAL` the microphone is
    not listening for a command — it is listening for one specific answer to
    one specific question — and routing those frames through the ordinary
    endpointer would transcribe "confirm paragon" as the next user request.
    """

    IDLE = "idle"
    LISTENING = "listening"
    SPEAKING = "speaking"
    AWAITING_APPROVAL = "awaiting_approval"


@dataclass(frozen=True)
class ToolCall:
    """A side effect the model wants. Never executed speculatively.

    Yielded by a responder alongside text. The pipeline routes text straight
    to TTS — it can be thrown away — and routes these to
    `SpeculativeDispatch.defer`, which holds them until the endpoint is
    confirmed. That asymmetry is the reason speculation is safe at all.
    """

    tool: str
    args: dict
    path_args: tuple[str, ...] = ()
    writes: bool = False
    tainted_args: frozenset[str] = frozenset()


class Responder(Protocol):
    """The LLM. Yields tokens and tool calls; stops when `cancel` is set."""

    def respond(
        self, transcript: Transcript, cancel: threading.Event
    ) -> Iterator[str | ToolCall]: ...


class ApprovalListener:
    """Captures one spoken answer to one approval prompt.

    A separate endpointer from the command one, and separate for a reason
    beyond tidiness: this one must stamp each utterance with the **wall-clock
    instant the audio began**, because that is what the gate's echo guard
    compares against. Audio timestamps derived from frame indices would be
    measuring the wrong clock, and the guard would silently start accepting
    the assistant's own voice.
    """

    def __init__(self, vad, transcriber, *, min_speech_ms: int = 200):
        from jarvis.voice.vad import Endpointer

        self._transcriber = transcriber
        self._frames: list[Frame] = []
        self._began_at: float | None = None
        self._answers: queue.Queue = queue.Queue()
        self._endpointer = Endpointer(
            vad,
            on_speech_start=self._speech_started,
            on_commit=self._utterance_finished,
            min_speech_ms=min_speech_ms,
            # No speculation here. There is nothing to speculate on: the
            # answer is one short phrase and acting early on a partial is
            # exactly what the gate refuses.
            speculate_ms=10_000,
        )

    def reset(self) -> None:
        self._endpointer.reset()
        self._frames.clear()
        self._began_at = None
        with self._answers.mutex:
            self._answers.queue.clear()

    def push(self, frame: Frame) -> None:
        self._frames.append(frame)
        self._endpointer.push(frame)

    def _speech_started(self, frame: Frame) -> None:
        self._began_at = time.monotonic()
        self._frames = [frame]

    def _utterance_finished(self, endpoint) -> None:
        frames, began_at = list(self._frames), self._began_at
        self._frames.clear()
        self._began_at = None

        def work() -> None:
            transcript = self._transcriber.transcribe(concat(frames), final=True)
            self._answers.put(Utterance(
                text=transcript.text,
                confidence=transcript.confidence,
                began_at=began_at if began_at is not None else time.monotonic(),
                is_final=True,
                no_speech_prob=transcript.no_speech_prob,
            ))

        threading.Thread(target=work, name="approval-stt", daemon=True).start()

    def next_answer(self, timeout: float) -> Utterance | None:
        try:
            return self._answers.get(timeout=timeout)
        except queue.Empty:
            return None


@dataclass
class TurnResult:
    turn_id: str
    trigger: str = "wake_word"
    """How this turn started. Recorded, never consulted — a hotkey turn and a
    wake-word turn are the same turn."""

    transcript: Transcript | None = None
    spoken: str = ""
    interrupted: bool = False
    cancelled_speculations: int = 0
    timer: TurnTimer | None = None
    effects_run: list = field(default_factory=list)
    tool_calls: list = field(default_factory=list)
    """Tool calls the model asked for. Populated at commit, never at speculate."""

    dropped_tool_calls: int = 0
    """Tool calls thrown away because the user kept talking. Non-zero here is
    the system working: those actions were never authorized and never ran."""

    approvals: list = field(default_factory=list)


ACKNOWLEDGE = "Yes?"
"""Reply to a turn that was only the wake word.

Worth having rather than sending "hey jarvis" to the model: it answers in
milliseconds instead of seconds, it costs nothing, and it is what a person
would say. The alternative is what actually happened — the model received
"Hey Jarvis. Hey Jarvis. Hey Jarvis." and spent fifteen seconds explaining
that the user appeared to be addressing a virtual assistant.
"""


FILLER = frozenset({
    "all", "right", "alright", "ok", "okay", "um", "uh", "er", "so", "well",
    "and", "yeah", "yes", "hey", "hi", "hello",
})
"""Words that may precede a wake phrase without counting as the question.

Whisper routinely prefixes the preroll with a throat-clear — "All right.
Hey Jarvis..." — and that is not what the user asked.
"""


ADDRESS_FORMS = (
    "hey_jarvis", "hi_jarvis", "ok_jarvis", "okay_jarvis", "yo_jarvis",
    "hey_jarvus", "hey_jarvis_jarvis", "jarvis",
)
"""Ways of addressing Jarvis that are not part of the question.

Only the *text* side. The acoustic detector still fires on hey_jarvis
alone, because openWakeWord ships models for alexa, hey_jarvis, hey_mycroft,
hey_rhasspy, timer and weather and nothing for a bare "Jarvis" — a real one
needs a trained model, not a list.

What this does fix is the transcript. Whisper hears "Jarvis, what's the
time?" and "Hey Jarvis, what's the time?" and the preroll hands over
whichever was said, so every form has to be removed before the question
reaches the model. Order does not matter here: the stripper loops, and
"hey", "ok" and "hi" are all in FILLER, so the bare "jarvis" pattern takes
the greeting with it. "hey_jarvus" is not a typo — base.en mishears the
name that way often enough to matter.
"""


def strip_wake_words(text: str, phrases) -> str:
    """Remove the wake phrase, and any filler before it, from a transcript.

    The preroll in `_utterance_frames` deliberately reaches back before the
    detection so a question begun early is not clipped. The cost is that the
    wake phrase lands in the transcript along with whatever preceded it, and
    all of it was being handed to the model as the question — which is why a
    session of saying "hey jarvis" got back fifteen-second essays explaining
    that the user appeared to be addressing a virtual assistant.

    Only a *leading* run is removed, so a wake phrase inside a real sentence
    survives: "remind me to say hey jarvis later" keeps its words. Trailing
    `?` and `!` are preserved, because stripping them changes a question
    into a statement and the model answers the two differently.
    """
    import re

    spoken = [p.replace("_", " ").strip().casefold() for p in phrases if p]
    spoken = [p for p in spoken if p]
    if not text or not spoken:
        return text.strip()

    patterns = [
        r"\b" + r"[\s,.!?-]+".join(re.escape(w) for w in phrase.split()) + r"\b"
        for phrase in spoken
    ]

    remaining = text
    while True:
        cut = None
        for pattern in patterns:
            match = re.search(pattern, remaining, re.IGNORECASE)
            if not match:
                continue
            # Leading only: nothing but filler may come before it.
            before = re.findall(r"[a-z0-9']+", remaining[:match.start()].lower())
            if any(word not in FILLER for word in before):
                continue
            if cut is None or match.end() < cut:
                cut = match.end()
        if cut is None:
            break
        remaining = remaining[cut:]

    remaining = remaining.lstrip(" ,.!?-\t\n").rstrip(" ,-\t\n")

    # Whatever is left is only a question if it contains something to
    # answer. The strip above is an ASCII whitelist and Whisper's silence
    # padding is not always ASCII — an ellipsis, a middot or an
    # ideographic full stop all survived it and were sent to the model as
    # though the user had asked something, which came back as "I didn't
    # get an answer for that one" instead of "Yes?". Testing for content
    # rather than enumerating punctuation cannot be outflanked the same way.
    if not any(c.isalnum() for c in remaining):
        return ""
    return remaining


SPEAKING_CEILING_S = 120.0
"""How long to keep waiting for a speculation that is still running.

Not a latency budget — the budget is enforced by speaking the first sentence
as soon as it exists. This is only the point at which a speculation is
treated as hung rather than slow, so it should sit far above any plausible
generation time. A measured `llama3.1:8b` turn is 28s; the previous value
here was 10s, which silently discarded every answer longer than that."""


NOTHING_GENERATED = "I didn't get an answer for that one. Try me again?"
NOTHING_IN_TIME = "That one took too long. Ask me again?"
SOMETHING_BROKE = "Something went wrong on my end."


CONVERSATION_IDLE_S = 300.0
"""How long the microphone stays open for follow-ups after a turn ends.

Saying the wake word before every sentence is not how people talk, so one
"hey jarvis" opens a window instead of buying a single turn. Five minutes
is the user's figure. The window is refreshed by *speech*, not by turns, so
thinking out loud between questions keeps it open and walking away closes
it.
"""

FOLLOW_UP_SPEECH_MS = 200.0
"""Speech needed to treat a follow-up as addressed to Jarvis.

One VAD window is 32ms and a cough clears that. This is deliberately above
the endpointer's own rising edge: a false start here costs a whole spurious
turn, where inside a turn it costs nothing.
"""


class FollowUpWindow:
    """Keeps the microphone open for follow-up turns after a wake word.

    Holds its own VAD instance rather than borrowing the endpointer's or the
    barge detector's. Those two are stateful and are mid-utterance when this
    one needs to be watching for the *start* of one, and sharing would make
    the three interfere in ways that only show up in conversation.
    """

    def __init__(self, vad, idle_s: float = CONVERSATION_IDLE_S):
        self._vad = vad
        self._idle_s = idle_s
        self._open_until = 0.0
        self._speech_ms = 0.0
        self._paused = False
        self._pending: list = []
        self._buffered = 0

    @property
    def enabled(self) -> bool:
        return self._idle_s > 0

    def refresh(self, now: float) -> None:
        """Start or extend the window. Called on every sign of the user."""
        if self.enabled:
            self._open_until = now + self._idle_s

    def pause(self, paused: bool) -> None:
        """Stop listening without giving up the window.

        Called while Jarvis is speaking. The deadline is deliberately left
        alone: playback is not the user going quiet, and a long answer must
        not spend the conversation it is part of.
        """
        self._paused = paused
        if paused:
            self._speech_ms = 0.0
            self._pending.clear()
            self._buffered = 0
            self._vad.reset()

    def close(self) -> None:
        self._open_until = 0.0
        self._speech_ms = 0.0
        self._pending.clear()
        self._buffered = 0
        self._vad.reset()

    def is_open(self, now: float) -> bool:
        return now < self._open_until

    def seconds_left(self, now: float) -> float:
        return max(0.0, self._open_until - now)

    def push(self, frame, now: float) -> bool:
        """True when the user has started speaking to a waiting Jarvis.

        Returns False once the window has lapsed, having closed itself, so
        the caller goes back to requiring the wake word without needing to
        track the deadline too.
        """
        import numpy as np

        if self._paused:
            return False
        if not self.is_open(now):
            if self._open_until:
                self.close()
            return False

        self._pending.append(frame.samples)
        self._buffered += len(frame.samples)
        if self._buffered < VAD_WINDOW:
            return False

        joined = np.concatenate(self._pending)
        window = joined[:VAD_WINDOW].astype(np.float32)
        leftover = joined[VAD_WINDOW:]
        self._pending = [leftover] if len(leftover) else []
        self._buffered = len(leftover)

        window_ms = VAD_WINDOW * 1000 / 16_000
        if self._vad.probability(window) >= SPEECH_THRESHOLD:
            self._speech_ms += window_ms
            if self._speech_ms >= FOLLOW_UP_SPEECH_MS:
                self._speech_ms = 0.0
                self.refresh(now)
                return True
        else:
            # Only a continuous run counts: silence resets the evidence, so
            # scattered room noise never accumulates into a turn.
            self._speech_ms = 0.0
        return False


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
        gate: VoiceApprovalGate | None = None,
        approval_vad=None,
        approval_timeout: float = 20.0,
        conversation_idle_s: float = CONVERSATION_IDLE_S,
        follow_up_vad=None,
        executor: Callable[[object, "ToolCall"], None] | None = None,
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

        self.player = Player(speaker, gate=self._gate_listening,
                             state=self.state)
        self.barge = BargeInDetector(
            barge_vad, self.state, on_barge_in=self.player.interrupt
        )
        self._partials = PartialStream(transcriber, interval_ms=partial_interval_ms)

        # Its own VAD instance: see FollowUpWindow's docstring on why this
        # is not the endpointer's or the barge detector's.
        self._follow_up = FollowUpWindow(
            follow_up_vad or type(barge_vad)(),
            idle_s=conversation_idle_s)

        # The approval channel. Optional so a pipeline can be built without a
        # broker for tests that are about audio, but a responder that emits a
        # ToolCall with no gate wired is a configuration error, not a silent
        # no-op — see `_execute`.
        self.gate = gate
        self._approval_timeout = approval_timeout
        self._approvals = (
            ApprovalListener(approval_vad, transcriber)
            if approval_vad is not None else None
        )
        self.phase = State.IDLE
        self._executor = executor
        self._gate_turn = None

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
        self._speculation_done = threading.Event()
        self._speculation_error: BaseException | None = None
        self._lock = threading.RLock()
        self.results: list[TurnResult] = []

    # -- frame path ------------------------------------------------------

    def push(self, frame: Frame) -> None:
        """Every captured frame goes here. Called on the capture thread.

        Routing is by phase. The two things worth noting:

        **Barge-in is off during an approval prompt.** Everywhere else the
        user can cut the assistant off mid-word. Not here: the prompt is
        reading out the concrete arguments of the action being approved, and
        letting it be interrupted means approving something you did not hear
        described. Informed consent beats interruptibility, and this is the
        one place that trade goes that way.

        **Approval frames do not reach the command endpointer.** Otherwise
        "confirm paragon" becomes the next user request.
        """
        position = self.ring.append(frame)

        if self.phase is State.AWAITING_APPROVAL:
            if self._approvals is not None:
                self._approvals.push(frame)
            return

        self.barge.push(frame)

        if not self._listening:
            # A wake word always works. While the follow-up window is open,
            # so does simply speaking — which is the point: "hey jarvis" buys
            # a conversation, not one question. The wake detector still runs
            # first, so saying it again inside the window is harmless rather
            # than being mistaken for the question (strip_wake_words removes
            # it either way).
            detection = self._wake.push(frame)
            if detection is not None:
                self._follow_up.refresh(time.monotonic())
                self._begin_turn(position)
                return
            if self._follow_up.push(frame, time.monotonic()):
                self._begin_turn(position, source="follow_up")
            return

        self._endpointer.push(frame)
        self._maybe_partial(frame)

    def _gate_listening(self, closed: bool) -> None:
        """Close both listeners while Jarvis is speaking, not just one.

        The wake detector was gated and the follow-up window was not, which
        was survivable only while follow-ups did not exist. Now that
        speaking is enough to start a turn, an ungated window hears the
        assistant's own voice through the microphone and answers it —
        Jarvis interviewing itself, in a loop, with the user watching.

        The window is paused rather than closed: a pause must not cost the
        user the remaining minutes of their conversation.
        """
        self._wake.gate(closed)
        self._follow_up.pause(closed)

    def trigger(self, source: str = "hotkey") -> bool:
        """Start listening without a wake word. The second ingress.

        A global hotkey in the overlay and the wake-word detector converge
        here. Not "roughly the same" — literally the same method, so there is
        no second path that could drift, skip the preroll, or begin a turn the
        endpointer is not watching. The only difference that survives is the
        `source` string, which is recorded and never consulted.

        Returns False if a turn is already running, so a stray hotkey during a
        turn is ignored rather than restarting it mid-sentence.
        """
        with self._lock:
            if self._listening or self.phase is not State.IDLE:
                return False
        self._begin_turn(self.ring.position, source=source)
        return True

    def _begin_turn(self, position: int, *, source: str = "wake_word") -> None:
        with self._lock:
            self._listening = True
            self.phase = State.LISTENING
            self._wake_position = position
            turn_id = uuid.uuid4().hex[:8]
            self._timer = TurnTimer(turn_id)
            self._timer.mark("wake")
            self._result = TurnResult(turn_id=turn_id, timer=self._timer,
                                      trigger=source)
            self._partials.reset()
            self._endpointer.reset()
            self._buffered_audio = []
            self._audio_ready.clear()
            # Every turn starts with its own speculation state. Clearing
            # _audio_ready but not these left the previous turn's "done"
            # flag set, and _speak breaks its wait the moment it sees that
            # flag — so the second turn of a session gave up before its
            # answer existed and spoke the nothing-generated line. The
            # first turn of a process always worked, which is what made it
            # look like a wake-word problem.
            self._speculation_done.clear()
            self._speculation_error = None
            self._gate_turn = None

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

                # The wake phrase is in there, because the preroll reaches
                # back before the detection on purpose. It is not part of
                # the question and must not reach the model.
                asked = strip_wake_words(
                    transcript.text,
                    tuple(getattr(self._wake, "words", ())) + ADDRESS_FORMS)
                transcript = replace(transcript, text=asked or transcript.text)
                with self._lock:
                    if self._result is not None:
                        self._result.transcript = transcript

                if not asked:
                    # Nothing but the wake word. Answer it directly: the
                    # model would take seconds to say the same thing, and
                    # what it actually said was an essay about how the user
                    # appeared to be addressing a virtual assistant.
                    events = iter((ACKNOWLEDGE,))
                else:
                    events = self._responder.respond(transcript, spec.cancelled)
                first_token_seen = False
                buffered: list = []

                # Text goes to TTS; tool calls go to the deferred queue and
                # nowhere else. This split is the whole safety property: audio
                # can be discarded, a sent email cannot.
                tokens = _split_effects(events, self.dispatch, spec)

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
            except Exception as exc:  # noqa: BLE001 - recorded, not raised
                # A failed speculation is silent *to the user* by
                # construction: nothing was played, so there is nothing to
                # notice. It must not be silent to the developer, and it was
                # — this used to `return` with a comment claiming the span
                # tree showed it, which it does not: a missing span says a
                # stage never closed, not what went wrong. A whole class of
                # failure in this thread was therefore invisible, and the
                # symptom was a voice session that transcribed perfectly and
                # never answered.
                self._speculation_error = exc
            finally:
                # Unconditional: `_speak` waits on this to tell "still
                # generating" apart from "finished with nothing to say".
                # Without it the only signal is a timeout, which cannot
                # distinguish a slow model from a broken one.
                self._speculation_done.set()

        thread = threading.Thread(target=work, name="speculation", daemon=True)
        self._speculation_thread = thread
        thread.start()

    def _on_cancel(self) -> None:
        """The user kept talking. Throw everything away, silently.

        `dropped` counts tool calls the model had queued. Non-zero is the
        system working, not failing: those actions were deferred rather than
        executed, so cancelling means they never reached `Broker.authorize`
        and never happened. Phase 2 asserted this count was zero, which was
        only true because nothing could defer yet.
        """
        dropped = self.dispatch.cancel()
        with self._lock:
            self._buffered_audio = []
            self._audio_ready.clear()
            self._speculation_done.clear()
            self._speculation_error = None
            if self._result is not None:
                self._result.cancelled_speculations += 1
                self._result.dropped_tool_calls += dropped
        if self._timer:
            self._timer.mark("cancelled")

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

        self.phase = State.SPEAKING
        for effect in effects:
            # Deferred side effects run here and only here, after the
            # endpoint is confirmed. This is the join between the voice
            # pipeline and the permission layer.
            self._execute(effect, result)

        # The audio is usually already synthesized; this wait is normally
        # a no-op, which is the entire point of speculating. When it is not
        # a no-op, wait on the speculation itself rather than on a clock:
        # this used to be a flat `wait(timeout=10.0)`, and a measured turn
        # on llama3.1:8b takes 28s, so every slow answer was discarded in
        # full and the turn went silent with no error anywhere.
        deadline = time.monotonic() + SPEAKING_CEILING_S
        while not self._audio_ready.wait(timeout=0.1):
            if self._speculation_done.is_set():
                break          # finished, and had nothing to say
            if time.monotonic() > deadline:
                break          # hung, rather than slow
        with self._lock:
            chunks = list(self._buffered_audio)

        if not chunks:
            # Silence is the one outcome a voice assistant must never
            # produce: the user cannot tell "did not hear me" from
            # "thinking" from "crashed", and will just say it again.
            chunks = self._say_why_there_is_nothing()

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
            self.phase = State.IDLE
            self._result = None
            # Hold the microphone open for a reply. Refreshed here as well
            # as on speech so the countdown starts when Jarvis stops
            # talking, not when the user last spoke — otherwise a long
            # answer eats the window it is supposed to be opening.
            self._follow_up.refresh(time.monotonic())
        if timer:
            timer.dump()

    # -- executing a confirmed tool call ---------------------------------

    def _say_why_there_is_nothing(self) -> list:
        """Audio for a turn that produced none, so the turn is never mute.

        Which line depends on how the speculation ended, because the three
        cases want different things from the user: retry, wait, or look at
        the logs. `_speculation_error` is the one that also needs reporting
        to the developer — it is the failure that used to vanish entirely.
        """
        if self._speculation_error is not None:
            line = SOMETHING_BROKE
            print(f"  speculation failed: "
                  f"{type(self._speculation_error).__name__}: "
                  f"{self._speculation_error}", file=sys.stderr)
        elif self._speculation_done.is_set():
            line = NOTHING_GENERATED
        else:
            line = NOTHING_IN_TIME
            print("  speculation still running at the ceiling; abandoning",
                  file=sys.stderr)
        try:
            return list(self._tts.stream([line]))
        except Exception as exc:  # noqa: BLE001 - nothing left to fall back to
            print(f"  could not speak the fallback: {exc}", file=sys.stderr)
            return []

    def _execute(self, call: ToolCall, result: TurnResult | None) -> None:
        """Authorize and run one deferred tool call. Never speculatively.

        This is the join between the voice pipeline and the permission layer,
        and it is deliberately the *only* one. Everything that reaches here
        has survived a confirmed endpoint, so the user is known to have
        finished speaking and the action is known not to be a guess.

        Authorization goes through `VoiceApprovalGate.guard`, which returns a
        Grant or raises — the pipeline never sees an `Outcome.APPROVED` and
        acts on it, because acting on a verdict rather than a grant is the
        mistake `guard` exists to prevent.
        """
        if result is not None:
            result.tool_calls.append(call)

        if self.gate is None:
            # A responder that emits tool calls into a pipeline with no gate
            # is a wiring error. Failing loudly beats silently dropping the
            # action *or* silently running it.
            raise RuntimeError(
                f"{call.tool} was requested but this pipeline has no approval "
                f"gate; construct VoicePipeline(gate=...) to execute tool calls"
            )

        from jarvis.broker import ToolRequest
        from jarvis.errors import ApprovalRequired, Denied, KillSwitchEngaged
        from jarvis.tiers import Origin

        request = ToolRequest(
            tool=call.tool, args=call.args, origin=Origin.USER_DIRECTED,
            path_args=call.path_args, writes=call.writes,
            tainted_args=call.tainted_args,
        )
        turn = self._turn_for_gate()

        try:
            grant = self.gate.guard(
                request, turn, speak=self._speak_text, listen=self._listen_for_approval
            )
        except ApprovalRequired:
            self._speak_text("I did not get a clear confirmation, so I have not done it.")
            if result is not None:
                result.approvals.append(("refused", call.tool))
            return
        except KillSwitchEngaged:
            # Not spoken and not swallowed. A halt ends the turn; announcing
            # it through the same speaker the halt was meant to silence is
            # the wrong instinct.
            raise
        except Denied as exc:
            self._speak_text(f"I cannot do that. {exc.reason}")
            if result is not None:
                result.approvals.append(("denied", call.tool))
            return

        if result is not None:
            result.effects_run.append(call)
            result.approvals.append(("approved", call.tool))
        self._run_grant(grant, call)

    def _run_grant(self, grant, call: ToolCall) -> None:
        """Hand the grant to an executor. Overridden by the host.

        The pipeline does not execute anything itself — it has no business
        knowing how `fs.write` works. What it owns is that nothing reaches an
        executor without a grant.
        """
        if self._executor is not None:
            self._executor(grant, call)

    def _turn_for_gate(self):
        """The TurnContext the gate records approval against.

        Held by the pipeline for the life of the turn so that an approval and
        the authorization it unblocks are the same turn — `Broker.approve`
        refuses across turns, and rightly.
        """
        if self._gate_turn is None:
            from jarvis.provenance import TurnContext

            self._gate_turn = TurnContext(user_present=True)
        return self._gate_turn

    def _speak_text(self, text: str) -> float:
        """Say something and return the wall-clock instant playback finished.

        The return value is not decoration: the gate's echo guard refuses any
        utterance whose audio began before playback finished plus a tail. Get
        this wrong and the assistant's own reading of the approval prompt
        becomes a valid approval.
        """
        chunks = list(self._tts.stream(iter([text])))
        self.player.play(chunks)
        return time.monotonic()

    def _listen_for_approval(self) -> Utterance | None:
        """Capture one spoken answer. Returns None on timeout.

        Flipping the phase is what redirects the microphone: while this is
        running, frames go to the approval listener and not to the command
        endpointer, and barge-in is off.
        """
        if self._approvals is None:
            return None
        previous = self.phase
        self._approvals.reset()
        self.phase = State.AWAITING_APPROVAL
        try:
            # Poll in slices rather than one long wait, so that an approval
            # arriving on the *overlay* stops the microphone promptly instead
            # of leaving the user listening to silence for the full timeout.
            deadline = time.monotonic() + self._approval_timeout
            while time.monotonic() < deadline:
                if self.gate is not None and self.gate.resolved_elsewhere.is_set():
                    return None
                answer = self._approvals.next_answer(timeout=0.2)
                if answer is not None:
                    return answer
            return None
        finally:
            self.phase = previous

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


def _split_effects(events, dispatch: SpeculativeDispatch, spec) -> Iterator[str]:
    """Yield text; divert tool calls into the deferred queue.

    A generator rather than a two-pass split, because the point is that text
    keeps flowing to TTS while the model is still producing. Buffering to find
    the tool calls first would give back the streaming this pipeline exists to
    have.

    `dispatch.defer` raises `Cancelled` if the speculation has been superseded
    while the model was talking, which stops the generator — correctly, since
    everything downstream of a cancelled speculation is discarded anyway.
    """
    for event in events:
        if isinstance(event, ToolCall):
            dispatch.defer(spec, event)
            continue
        yield event
