"""Voice pipeline behaviour: gating, barge-in, speculation, cancellation.

These use the deterministic stand-ins, not the real models. That is the point:
`ScriptedWake` fires on a chosen frame, `ScriptedVAD` reports a chosen speech
pattern, `SilentSynthesizer` produces silence proportional to the text. A test
that depends on whether openWakeWord scores a particular wav above threshold
is testing the model, not the pipeline, and it fails for reasons nobody can
act on.

The real models are exercised by `jarvis.voice.bench`, which measures latency
and is not a pass/fail test — a latency assertion in CI fails on a loaded
build machine and gets deleted within a month.
"""

from __future__ import annotations

import threading
import time

import numpy as np
import pytest

from jarvis.voice.audio import FRAME_SAMPLES, ArraySource, Frame, RingBuffer
from jarvis.voice.playback import BargeInDetector, NullSpeaker, Player, PlaybackState
from jarvis.voice.spans import TurnTimer
from jarvis.voice.stt import ScriptedSTT
from jarvis.voice.tts import (
    TTS_SAMPLE_RATE,
    AudioChunk,
    SilentSynthesizer,
    StreamingTTS,
    sentences,
)
from jarvis.voice.vad import (
    Cancelled,
    Endpointer,
    ScriptedVAD,
    SpeculativeDispatch,
    State,
)
from jarvis.voice.wake import ScriptedWake


def frames(count: int, *, loud: bool = False):
    amplitude = 0.4 if loud else 0.0
    for index in range(count):
        yield Frame(
            samples=np.full(FRAME_SAMPLES, amplitude, dtype=np.float32), index=index
        )


# -- ring buffer ---------------------------------------------------------


def test_ring_positions_do_not_restart_with_the_source():
    """The bug that made turn three's transcript contain turns one and two.

    Two sources both start at frame index 0. A slice keyed on `Frame.index`
    would pick up the first source's audio; ring positions must not.
    """
    ring = RingBuffer()
    for frame in frames(10):
        ring.append(frame)
    boundary = ring.position
    for frame in frames(5):  # a new source: indices restart at 0
        ring.append(frame)

    assert len(ring.since(boundary)) == 5
    assert [f.index for f in ring.since(boundary)] == [0, 1, 2, 3, 4]


# -- endpointing ---------------------------------------------------------


def drive(endpointer, pattern: str) -> None:
    """Feed one VAD window per character: '#' speech, '.' silence."""
    windows = {i for i, ch in enumerate(pattern) if ch == "#"}
    endpointer._vad.speech_frames = windows
    # Two frames per 512-sample VAD window at FRAME_SAMPLES=256.
    for index in range(len(pattern) * 2):
        endpointer.push(
            Frame(samples=np.zeros(FRAME_SAMPLES, dtype=np.float32), index=index)
        )


@pytest.fixture
def events():
    return {"speculate": 0, "commit": 0, "cancel": 0}


@pytest.fixture
def endpointer(events):
    return Endpointer(
        ScriptedVAD(),
        on_speculate=lambda e: events.__setitem__("speculate", events["speculate"] + 1),
        on_commit=lambda e: events.__setitem__("commit", events["commit"] + 1),
        on_cancel=lambda: events.__setitem__("cancel", events["cancel"] + 1),
    )


def test_speech_then_long_silence_speculates_then_commits(endpointer, events):
    drive(endpointer, "#" * 12 + "." * 20)
    assert events["speculate"] == 1
    assert events["commit"] == 1
    assert events["cancel"] == 0


def test_speculation_fires_before_commit_not_with_it(endpointer, events):
    """The whole design: a short pause starts work, a long one releases it.

    A pause too short to commit must still speculate — otherwise the commit
    window is dead time and nothing has been gained.
    """
    drive(endpointer, "#" * 12 + "." * 8)
    assert events["speculate"] == 1, "no speculation on the short pause"
    assert events["commit"] == 0, "committed on a pause that is too short"


def test_resumed_speech_cancels_the_speculation(endpointer, events):
    """The user paused mid-sentence and carried on."""
    drive(endpointer, "#" * 12 + "." * 8 + "#" * 12 + "." * 20)
    assert events["cancel"] == 1
    assert events["commit"] == 1


def test_a_cough_is_not_a_turn(endpointer, events):
    """Below MIN_SPEECH_MS, nothing dispatches at all."""
    drive(endpointer, "#" * 2 + "." * 20)
    assert events["speculate"] == 0
    assert events["commit"] == 0


def test_hysteresis_holds_state_through_a_marginal_frame():
    """One threshold makes the state flap, and flapping cancels speculations
    that should have survived."""
    marginal = ScriptedVAD()
    marginal.probability = lambda w: 0.42  # between the two thresholds
    endpointer = Endpointer(marginal)
    endpointer.state = State.SPEECH
    endpointer._speech_ms = 1000.0
    for index in range(6):
        endpointer.push(
            Frame(samples=np.zeros(FRAME_SAMPLES, dtype=np.float32), index=index)
        )
    assert endpointer.state is State.SPEECH, "marginal probability flipped the state"


# -- speculation and side effects ----------------------------------------


def test_a_cancelled_speculation_runs_no_side_effect():
    """The invariant that makes cancellation safe.

    Tokens can be thrown away. A sent email cannot. If a speculation could
    execute a tool, "cancel if the user continues" would be a lie.
    """
    dispatch = SpeculativeDispatch()
    ran = []

    spec = dispatch.begin()
    dispatch.defer(spec, lambda: ran.append("sent the email"))
    assert ran == [], "the effect ran at defer time"

    dispatch.cancel()
    assert ran == [], "a cancelled speculation executed its effect"


def test_a_committed_speculation_runs_its_effects_in_order():
    dispatch = SpeculativeDispatch()
    ran = []
    spec = dispatch.begin()
    dispatch.defer(spec, lambda: ran.append("first"))
    dispatch.defer(spec, lambda: ran.append("second"))

    for effect in dispatch.commit():
        effect()
    assert ran == ["first", "second"]


def test_deferring_onto_a_cancelled_speculation_raises():
    """A worker that keeps going after cancellation must not be able to queue
    work that a later commit would then run."""
    dispatch = SpeculativeDispatch()
    spec = dispatch.begin()
    dispatch.cancel()
    with pytest.raises(Cancelled):
        dispatch.defer(spec, lambda: None)


def test_a_new_speculation_supersedes_the_previous_one():
    dispatch = SpeculativeDispatch()
    first = dispatch.begin()
    second = dispatch.begin()
    assert first.cancelled.is_set()
    assert second.live
    assert second.generation > first.generation


def test_committing_a_superseded_speculation_yields_nothing():
    dispatch = SpeculativeDispatch()
    first = dispatch.begin()
    dispatch.defer(first, lambda: None)
    dispatch.begin()  # supersedes
    assert dispatch.commit() == []


# -- sentence chunking ---------------------------------------------------


def test_the_first_sentence_is_emitted_before_the_stream_ends():
    """The entire latency argument. If this buffers to completion, audio
    cannot start before the response exists."""
    produced = []

    def slow_tokens():
        for token in ["The weather is sunny. ", "It will stay that way. "]:
            produced.append(token)
            yield token

    stream = sentences(slow_tokens())
    first = next(stream)
    assert first == "The weather is sunny."
    assert len(produced) == 1, "the whole stream was consumed before yielding"


def test_abbreviations_do_not_end_a_sentence():
    out = list(sentences(["Dr. Smith will see you now. Please wait."]))
    assert out[0] == "Dr. Smith will see you now."


def test_a_runaway_sentence_is_broken_rather_than_buffered():
    """A model emitting a comma-spliced paragraph must not defer all audio."""
    long_text = "and then " * 60
    out = list(sentences([long_text]))
    assert len(out) > 1
    assert all(len(chunk) <= 260 for chunk in out)


def test_tts_streams_chunks_as_they_are_synthesized():
    synth = SilentSynthesizer(ms_per_char=1.0)
    tts = StreamingTTS(synth)
    chunks = list(tts.stream(iter(["One thing here. ", "Two things here. "])))
    assert [c.text for c in chunks] == ["One thing here.", "Two things here."]
    assert [c.index for c in chunks] == [0, 1]


def test_tts_stops_synthesizing_when_cancelled():
    synth = SilentSynthesizer(ms_per_char=1.0)
    cancel = threading.Event()

    def many():
        for i in range(50):
            yield f"Sentence number {i} here. "

    stream = StreamingTTS(synth).stream(many(), cancel=cancel)
    next(stream)
    cancel.set()
    list(stream)
    time.sleep(0.05)
    assert len(synth.spoken) < 50, "cancellation did not stop the synthesizer"


# -- gating and barge-in -------------------------------------------------


def chunk(seconds: float, text: str = "hello", amplitude: float = 0.3) -> AudioChunk:
    return AudioChunk(
        samples=np.full(int(TTS_SAMPLE_RATE * seconds), amplitude, dtype=np.float32),
        text=text, index=0,
    )


def test_the_wake_detector_is_gated_during_playback():
    """Without this the assistant says its own name and wakes itself. It
    loops, and it is trivially reproducible."""
    wake = ScriptedWake(fire_at=[])
    speaker = NullSpeaker(TTS_SAMPLE_RATE)
    player = Player(speaker, gate=wake.gate, gate_tail_ms=10_000)

    gated_during: list[bool] = []

    class Watching:
        sample_rate = TTS_SAMPLE_RATE

        def write(self, samples):
            gated_during.append(wake._gated)

        def stop(self): ...
        def drain(self): ...

    player = Player(Watching(), gate=wake.gate, gate_tail_ms=10_000)
    player.play([chunk(0.1)])

    assert gated_during and all(gated_during), "the detector saw playback audio"
    assert wake._gated, "the gate reopened the instant playback stopped"


def test_the_gate_reopens_after_the_tail():
    wake = ScriptedWake(fire_at=[])
    player = Player(NullSpeaker(TTS_SAMPLE_RATE), gate=wake.gate, gate_tail_ms=30)
    player.play([chunk(0.02)])
    time.sleep(0.15)
    assert not wake._gated


def test_a_gated_detector_cannot_fire_even_on_its_trigger_frame():
    """Belt and braces: the gate is not just 'we stop calling push'."""
    wake = ScriptedWake(fire_at=[3])
    wake.gate(True)
    for frame in frames(6):
        assert wake.push(frame) is None
    assert wake.gated_frames == 6


def test_barge_in_stops_playback():
    state = PlaybackState()
    speaker = NullSpeaker(TTS_SAMPLE_RATE, realtime=True)
    player = Player(speaker, gate=lambda closed: None, state=state)

    always_speech = ScriptedVAD()
    always_speech.probability = lambda w: 1.0
    detector = BargeInDetector(always_speech, state, on_barge_in=player.interrupt,
                               min_ms=30)

    def interrupt_soon():
        time.sleep(0.08)
        for frame in frames(40, loud=True):
            detector.push(frame)

    threading.Thread(target=interrupt_soon, daemon=True).start()
    # Quiet playback so the user's 0.4 exceeds ECHO_RATIO x reference. With a
    # louder reference the suppression correctly refuses to call this speech —
    # which is what test_barge_in_ignores_the_assistants_own_echo asserts.
    completed = player.play([chunk(2.0, amplitude=0.02)])

    assert not completed, "playback ran to completion despite barge-in"
    assert detector.fired >= 1
    assert speaker.total_ms < 2000, "the whole chunk was played anyway"


def test_barge_in_ignores_the_assistants_own_echo():
    """The mic hears the speaker. A detector with no echo suppression fires
    on every word the assistant says."""
    state = PlaybackState()
    state.playing = True
    state.reference_rms = 0.4  # loud playback

    always_speech = ScriptedVAD()
    always_speech.probability = lambda w: 1.0
    fired = []
    detector = BargeInDetector(always_speech, state,
                               on_barge_in=lambda: fired.append(1), min_ms=30)

    # Mic level typical of echo: below reference * ECHO_RATIO.
    for frame in frames(60, loud=False):
        detector.push(Frame(
            samples=np.full(FRAME_SAMPLES, 0.35, dtype=np.float32), index=frame.index
        ))
    assert fired == [], "echo at 0.35 against a 0.4 reference triggered barge-in"


def test_barge_in_fires_on_speech_louder_than_the_echo():
    """Control for the test above: suppression must not suppress everything."""
    state = PlaybackState()
    state.playing = True
    state.reference_rms = 0.05  # quiet playback

    always_speech = ScriptedVAD()
    always_speech.probability = lambda w: 1.0
    fired = []
    detector = BargeInDetector(always_speech, state,
                               on_barge_in=lambda: fired.append(1), min_ms=30)
    for frame in frames(60, loud=True):
        detector.push(frame)
    assert fired, "real speech over quiet playback did not interrupt"


def test_barge_in_needs_persistence_not_one_frame():
    state = PlaybackState()
    state.playing = True
    state.reference_rms = 0.0

    always_speech = ScriptedVAD()
    always_speech.probability = lambda w: 1.0
    fired = []
    detector = BargeInDetector(always_speech, state,
                               on_barge_in=lambda: fired.append(1), min_ms=200)
    for frame in frames(2, loud=True):
        detector.push(frame)
    assert fired == [], "a single frame cut the assistant off"


def test_barge_in_is_inert_when_nothing_is_playing():
    state = PlaybackState()
    state.playing = False
    always_speech = ScriptedVAD()
    always_speech.probability = lambda w: 1.0
    fired = []
    detector = BargeInDetector(always_speech, state,
                               on_barge_in=lambda: fired.append(1), min_ms=10)
    for frame in frames(60, loud=True):
        detector.push(frame)
    assert fired == []


# -- spans ---------------------------------------------------------------


def test_marks_default_to_first_wins():
    timer = TurnTimer("t", clock=iter([0.0, 1.0, 2.0, 3.0]).__next__)
    timer.mark("wake")
    timer.mark("wake")
    assert timer.between("wake", "wake") == 0.0


def test_last_wins_marks_track_the_most_recent_occurrence():
    """`speech_end` fires on every pause, including a mid-sentence breath.
    Keeping the first turned that breath into a 2-second latency outlier.

    Both policies are exercised on the same tick sequence so the difference
    is the assertion, not the setup: first-wins reports 2000ms of "system
    latency" for a turn whose real latency was 1000ms.
    """
    def timer_with(last: bool) -> TurnTimer:
        # The constructor consumes one tick for started_at.
        ticks = iter([0.0, 1.0, 2.0, 3.0])
        timer = TurnTimer("t", clock=lambda: next(ticks))
        timer.mark("speech_end", last=last)   # breath, at t=1
        timer.mark("speech_end", last=last)   # real end, at t=2
        timer.mark("first_audio_out")         # at t=3
        return timer

    assert timer_with(last=True).response_ms == pytest.approx(1000.0)
    assert timer_with(last=False).response_ms == pytest.approx(2000.0)


def test_the_two_totals_are_reported_separately():
    """wake→audio contains the user's utterance; speech_end→audio does not.
    Quoting only the first would make a slow system look fine after a long
    question, and a fast one look broken after a short one."""
    ticks = iter([0.0, 0.0, 5.0, 6.0, 6.0, 6.0])
    timer = TurnTimer("t", clock=lambda: next(ticks))
    timer.mark("wake")
    timer.mark("speech_end", last=True)
    timer.mark("first_audio_out")
    assert timer.wake_to_first_audio_ms == pytest.approx(6000.0)
    assert timer.response_ms == pytest.approx(1000.0)
    assert "OVER" in timer.report()


def test_the_report_names_the_over_budget_case():
    ticks = iter([0.0, 0.0, 0.1, 0.2])
    timer = TurnTimer("t", clock=lambda: next(ticks))
    timer.mark("speech_end", last=True)
    timer.mark("first_audio_out")
    assert "OK" in timer.report()


# -- a turn that produces no audio must still produce sound ---------------

def _mute_pipeline(responder=None):
    """A pipeline wired with doubles, for the no-audio paths only."""
    import numpy as np

    from jarvis.voice.pipeline import VoicePipeline
    from jarvis.voice.tts import SilentSynthesizer, StreamingTTS
    from jarvis.voice.vad import SileroVAD

    class Wake:
        """Real pipelines gate the microphone while speaking; the double
        records the calls so playback can run without a sound card."""

        def __init__(self):
            self.gated = []

        def gate(self, on):
            self.gated.append(on)

        def feed(self, frame):
            return None

    class Transcriber:
        def transcribe(self, audio, final=False):
            raise AssertionError("not reached in these tests")

    class Speaker:
        """Matches the Speaker protocol in playback.py: write(), not play()."""

        def __init__(self):
            self.played = []

        def write(self, samples):
            self.played.append(samples)

    speaker = Speaker()
    pipeline = VoicePipeline(
        wake=Wake(), vad=SileroVAD(), barge_vad=SileroVAD(),
        transcriber=Transcriber(),
        responder=responder or (lambda *a, **k: iter(())),
        tts=StreamingTTS(SilentSynthesizer()), speaker=speaker,
    )
    pipeline.test_speaker = speaker
    return pipeline


def test_a_turn_that_generates_nothing_still_says_something():
    """Silence is the one outcome a voice assistant must never produce.

    The user cannot tell "didn't hear me" from "thinking" from "crashed",
    and will simply repeat themselves — which is exactly what a real session
    did, six times, while the pipeline discarded every answer.
    """
    from jarvis.voice.pipeline import (NOTHING_GENERATED, NOTHING_IN_TIME,
                                       SOMETHING_BROKE)

    p = _mute_pipeline()

    # Finished, with nothing to say.
    p._speculation_done.set()
    spoken = " ".join(c.text for c in p._say_why_there_is_nothing())
    assert spoken == NOTHING_GENERATED
    assert spoken, "must not be empty"

    # Still running when the ceiling was reached.
    p._speculation_done.clear()
    assert " ".join(c.text for c in p._say_why_there_is_nothing()) == NOTHING_IN_TIME

    # Failed. The line differs because the user should stop retrying.
    p._speculation_error = RuntimeError("provider exploded")
    assert " ".join(c.text for c in p._say_why_there_is_nothing()) == SOMETHING_BROKE


def test_a_failed_speculation_is_recorded_rather_than_swallowed():
    """It used to `return` bare, so the failure left no trace anywhere.

    A voice session transcribed perfectly and never answered, with no error
    on the console and nothing in the span tree that named a cause.
    """
    p = _mute_pipeline()
    assert p._speculation_error is None

    boom = RuntimeError("provider exploded")
    p._speculation_error = boom
    assert p._speculation_error is boom

    # And the recorded failure is what picks the spoken line.
    from jarvis.voice.pipeline import SOMETHING_BROKE
    p._speculation_done.set()
    assert " ".join(c.text for c in p._say_why_there_is_nothing()) == SOMETHING_BROKE


def test_the_speaking_ceiling_is_above_a_real_local_generation():
    """The bug was a flat 10s wait against a measured 28s turn.

    Pinned with the measurement in the assertion message so that lowering it
    back into the range of a real answer fails loudly rather than silently
    dropping long replies.
    """
    from jarvis.voice.pipeline import SPEAKING_CEILING_S

    assert SPEAKING_CEILING_S >= 60.0, (
        "a measured llama3.1:8b voice turn takes 28s; a ceiling anywhere "
        f"near that discards whole answers (got {SPEAKING_CEILING_S}s)")


def test_speak_itself_emits_the_fallback_rather_than_playing_nothing():
    """The call site, not just the helper.

    Testing `_say_why_there_is_nothing` in isolation passes happily while
    `_speak` ignores it and plays an empty list — which is the original bug
    exactly. This drives `_speak` with no buffered audio and asserts the
    speaker actually received samples.
    """
    p = _mute_pipeline()
    p._speculation_done.set()          # finished, produced nothing
    p._speak([])                       # no deferred effects

    played = p.test_speaker.played
    assert played, "the speaker received nothing: the turn was mute"
    assert sum(len(s) for s in played) > 0, "played samples are empty"


def test_the_speculation_thread_records_its_own_failure():
    """Drives the real thread, not the recorded state.

    Setting `_speculation_error` by hand tests the consumer and leaves the
    producer unguarded — deleting the assignment in `_on_speculate` passed
    that way. This lets a responder raise inside the thread and asserts the
    exception is both captured and announced as finished, which is what the
    bare `except: return` failed to do.
    """
    import numpy as np

    from jarvis.voice.spans import TurnTimer

    class Boom:
        def respond(self, transcript, cancel):
            raise RuntimeError("provider exploded")

    p = _mute_pipeline(responder=Boom())

    # A real Transcript, not a stand-in: the pipeline rewrites it with
    # dataclasses.replace to strip the wake phrase, which is part of the
    # Transcriber protocol's contract rather than defensive behaviour.
    from jarvis.voice.stt import Transcript

    said = Transcript(text="hey jarvis what can you do?", is_final=True,
                      confidence=0.9)
    p._transcriber.transcribe = lambda audio, final=False: said
    p._timer = TurnTimer("test-turn")
    p.ring.push_samples(np.zeros(1600, dtype=np.float32)) if hasattr(
        p.ring, "push_samples") else None

    p._on_speculate(endpoint=None)
    assert p._speculation_done.wait(timeout=10.0), (
        "the thread never announced it was finished, so `_speak` can only "
        "learn about this by timing out")
    assert p._speculation_error is not None, (
        "the failure was swallowed: nothing records why the turn was mute")
    assert "exploded" in str(p._speculation_error)


# -- the wake phrase is not part of the question --------------------------

def test_the_wake_phrase_is_stripped_but_a_real_sentence_is_not():
    """The preroll reaches back before the detection, so the phrase is in
    the transcript — and it was being handed to the model as the question.

    A real session of saying "hey jarvis" got back essays explaining that
    the user appeared to be addressing a virtual assistant. The model was
    answering correctly; it was asked the wrong thing.
    """
    from jarvis.voice.pipeline import strip_wake_words

    def f(text):
        return strip_wake_words(text, ["hey_jarvis"])

    # Nothing but the wake word, however many times, with Whisper's filler.
    assert f("All right. Hey Jarvis. Hey Jarvis. Hey Jarvis.") == ""
    assert f("Hey Jarvis!") == ""
    assert f("hey jarvis") == ""

    # The question survives, the trigger does not.
    assert f("Hey Jarvis, what can you do?") == "what can you do?"
    assert f("All right. Hey, Jarvis. Hey, Jarvis. What is the weather?") == (
        "What is the weather?")

    # Leading run only — a wake phrase inside a sentence is content.
    assert f("hey jarvis remind me to say hey jarvis later") == (
        "remind me to say hey jarvis later")

    # Nothing to strip changes nothing, full stop included.
    assert f("Turn on the lights.") == "Turn on the lights."

    # Whisper's silence padding is not always ASCII, and an ASCII-only
    # punctuation whitelist let an ellipsis through as a question. A live
    # session answered "I didn't get an answer for that one" where it
    # should have said "Yes?". Content, not a character list, decides.
    for padding in (". . . . .", "\u2026", "\u2026\u2026\u2026", " \u00b7 \u00b7 \u00b7",
                    "\u3002\u3002", " -- ", "!?", "\u2014\u2014"):
        assert f("Hey Jarvis" + padding) == "", (
            f"{padding!r} survived as a question")

    # A number is content even with no letters in it.
    assert f("Hey Jarvis 42") == "42"

    # Trailing ? and ! are kept: stripping them turns a question into a
    # statement, which the model answers differently.
    assert f("Hey Jarvis, are you there?").endswith("?")
    assert f("Hey Jarvis, stop!").endswith("!")

    # A different wake word is honoured.
    assert strip_wake_words("Computer, status report", ["computer"]) == (
        "status report")


def test_a_bare_wake_word_is_answered_without_asking_the_model():
    """"Yes?" in milliseconds, instead of seconds of generation.

    Asserts the responder is never consulted, not merely that the reply is
    short — the whole point is skipping the model, and a test that only
    checked the text would pass while still paying for a generation.
    """
    from jarvis.voice.pipeline import ACKNOWLEDGE
    from jarvis.voice.spans import TurnTimer
    from jarvis.voice.stt import Transcript

    asked = []

    class Counting:
        def respond(self, transcript, cancel):
            asked.append(transcript.text)
            return iter(("should not be reached",))

    p = _mute_pipeline(responder=Counting())
    p._transcriber.transcribe = lambda audio, final=False: Transcript(
        text="All right. Hey Jarvis. Hey Jarvis.", is_final=True,
        confidence=0.9)
    p._timer = TurnTimer("wake-only")

    p._on_speculate(endpoint=None)
    assert p._speculation_done.wait(timeout=10.0)
    assert p._speculation_error is None, p._speculation_error

    assert asked == [], f"the model was asked anyway: {asked}"
    spoken = " ".join(c.text for c in p._buffered_audio)
    assert spoken == ACKNOWLEDGE, f"said {spoken!r}"


def test_a_real_question_still_reaches_the_model_without_its_trigger():
    """The other half: stripping must not swallow the question itself."""
    from jarvis.voice.spans import TurnTimer
    from jarvis.voice.stt import Transcript

    asked = []

    class Capturing:
        def respond(self, transcript, cancel):
            asked.append(transcript.text)
            return iter(("Fine.",))

    p = _mute_pipeline(responder=Capturing())
    p._transcriber.transcribe = lambda audio, final=False: Transcript(
        text="Hey Jarvis, what is the weather?", is_final=True, confidence=0.9)
    p._timer = TurnTimer("real-question")

    p._on_speculate(endpoint=None)
    assert p._speculation_done.wait(timeout=10.0)
    assert asked == ["what is the weather?"], asked


def test_a_second_turn_is_not_poisoned_by_the_first_turns_speculation():
    """Two identical turns must behave identically.

    The first turn of a process worked and the next one answered with the
    nothing-generated line, which read as a wake-word fault: "I have to say
    hey jarvis twice." The cause was state. `_begin_turn` cleared
    `_audio_ready` but not `_speculation_done`, so turn two started with
    turn one's completion flag still set, and `_speak` breaks its wait the
    moment it sees that flag — before the new answer existed.
    """
    from jarvis.voice.pipeline import NOTHING_GENERATED
    from jarvis.voice.spans import TurnTimer
    from jarvis.voice.stt import Transcript

    p = _mute_pipeline(responder=type("R", (), {
        "respond": lambda self, t, c: iter(("The answer.",))})())
    p._transcriber.transcribe = lambda audio, final=False: Transcript(
        text="Hey Jarvis, what is the weather?", is_final=True,
        confidence=0.9)

    said = []
    for turn in (1, 2):
        p._timer = TurnTimer(f"turn-{turn}")
        p._begin_turn(position=0)
        assert not p._speculation_done.is_set(), (
            f"turn {turn} began with a stale completion flag")
        p._on_speculate(endpoint=None)
        assert p._speculation_done.wait(timeout=10.0)
        # `_speak` clears `_result` when the turn ends, so hold the
        # reference: it is the same object the spoken text is recorded on.
        result = p._result
        p._speak([])
        said.append(result.spoken)

    assert said[0] == said[1], f"turn 1 said {said[0]!r}, turn 2 {said[1]!r}"
    for turn, text in enumerate(said, 1):
        assert NOTHING_GENERATED not in text, f"turn {turn} gave up"
        assert "answer" in text.lower(), f"turn {turn} lost the answer"


def _follow_up(idle_s=300.0, speech=True):
    """A FollowUpWindow over a VAD that answers speech/not-speech on demand."""
    from jarvis.voice.pipeline import FollowUpWindow

    class VAD:
        def __init__(self):
            self.speaking = speech
            self.resets = 0

        def probability(self, window):
            return 0.9 if self.speaking else 0.01

        def reset(self):
            self.resets += 1

    vad = VAD()
    return FollowUpWindow(vad, idle_s=idle_s), vad


def _frames(n):
    """n frames of the pipeline's real frame size."""
    import numpy as np

    from jarvis.voice.audio import FRAME_SAMPLES, Frame

    return [Frame(samples=np.zeros(FRAME_SAMPLES, dtype=np.float32), index=i)
            for i in range(n)]


def test_a_follow_up_needs_no_wake_word_while_the_window_is_open():
    """Saying the wake word before every sentence is not how people talk."""
    window, _ = _follow_up()

    # Closed until something opens it: speech alone must not wake Jarvis.
    assert not window.is_open(now=0.0)
    assert not any(window.push(f, now=0.0) for f in _frames(40))

    window.refresh(now=0.0)
    assert window.is_open(now=0.0)
    assert any(window.push(f, now=1.0) for f in _frames(40)), (
        "speech inside the window did not start a turn")


def test_the_window_lapses_after_five_idle_minutes():
    window, vad = _follow_up(idle_s=300.0)
    window.refresh(now=0.0)

    assert window.is_open(now=299.0)
    assert not window.is_open(now=301.0)

    # Lapsed, so speech is no longer enough, and it tidies up after itself.
    assert not any(window.push(f, now=301.0) for f in _frames(40))
    assert vad.resets == 1, "a lapsed window left its VAD mid-utterance"


def test_speaking_resets_the_countdown_rather_than_running_it_down():
    """The user's requirement: the timer restarts every time they speak.

    Without this a conversation dies five minutes after it began, however
    much was said in between.
    """
    window, _ = _follow_up(idle_s=300.0)
    window.refresh(now=0.0)

    # Speak at 290s - just inside - and the window must reach well past 300.
    assert any(window.push(f, now=290.0) for f in _frames(40))
    assert window.is_open(now=500.0), "speech did not extend the window"
    assert window.seconds_left(now=290.0) == 300.0


def test_a_cough_is_not_a_follow_up():
    """One VAD window is 32ms. A spurious turn is worse than a missed one."""
    from jarvis.voice.pipeline import FOLLOW_UP_SPEECH_MS

    window, vad = _follow_up()
    window.refresh(now=0.0)

    # Two windows of speech is ~64ms, well under the threshold.
    assert not any(window.push(f, now=1.0) for f in _frames(4)), (
        f"{FOLLOW_UP_SPEECH_MS}ms required, but a blip was enough")

    # Broken-up noise must not accumulate across silence either.
    for _ in range(10):
        vad.speaking = True
        got = [window.push(f, now=1.0) for f in _frames(2)]
        vad.speaking = False
        got += [window.push(f, now=1.0) for f in _frames(6)]
        assert not any(got), "scattered noise accumulated into a turn"


def test_conversation_mode_can_be_turned_off_entirely():
    window, _ = _follow_up(idle_s=0.0)
    assert not window.enabled
    window.refresh(now=0.0)
    assert not window.is_open(now=0.0), "idle_s=0 still opened a window"


def test_jarvis_answers_to_more_than_one_name():
    """"Hey Jarvis" is one way of addressing him, not the only one.

    The acoustic detector still only fires on hey_jarvis — openWakeWord
    ships no bare-"Jarvis" model — but whatever the transcript says, the
    address has to come off before the question reaches the model.
    """
    from jarvis.voice.pipeline import ADDRESS_FORMS, strip_wake_words

    def f(text):
        return strip_wake_words(text, ADDRESS_FORMS)

    for greeting in ("Hey Jarvis", "Jarvis", "Ok Jarvis", "Okay Jarvis",
                     "Hi Jarvis", "Yo Jarvis", "Hey Jarvus", "jarvis"):
        for sep in (", ", ". ", " "):
            said = f"{greeting}{sep}what is the time?"
            assert f(said) == "what is the time?", f"{said!r} -> {f(said)!r}"

    # Address with nothing after it is an address, not a question.
    for bare in ("Jarvis", "Jarvis.", "Hey Jarvis", "hey jarvis!"):
        assert f(bare) == "", f"{bare!r} should strip to nothing"

    # The name inside a sentence is part of the sentence.
    keep = "remind me to say hey jarvis later"
    assert f(keep) == keep
    # And a question that never named him is untouched.
    assert f("What is the time?") == "What is the time?"
