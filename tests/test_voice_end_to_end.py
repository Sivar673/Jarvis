"""The whole voice path, driven by frames rather than by method calls.

Everything else in the voice tests pokes one component or calls a private
method directly. That is how a session could pass 900 tests and still fail
on the second thing the user said: no test ever pushed audio through
`push()` twice and listened to what came out.

The doubles here are the two that cannot be real without a microphone and a
speaker — the wake detector and the VAD, both of which already ship scripted
versions for exactly this. Everything between them is the real thing: the
real endpointer, the real speculation thread, the real wake-phrase
stripping, the real TTS chunking, the real player.
"""

from __future__ import annotations

import time

import numpy as np

from jarvis.voice.audio import FRAME_SAMPLES, Frame
from jarvis.voice.pipeline import VoicePipeline
from jarvis.voice.stt import Transcript
from jarvis.voice.tts import SilentSynthesizer, StreamingTTS
from jarvis.voice.vad import ScriptedVAD
from jarvis.voice.wake import ScriptedWake

# A VAD window is 512 samples against a 256-sample frame, so two frames make
# one probability call and the scripted indices below are *windows*. The
# endpointer needs MIN_SPEECH_MS of speech (~8 windows) and then COMMIT_MS of
# silence (~16) before it will commit, and it resets the scripted VAD when a
# turn begins, which is why every script starts at zero.
SPEAKING = set(range(0, 20))


class _Speaker:
    def __init__(self):
        self.played: list = []

    def write(self, samples):
        self.played.append(samples)


def _build(*, wake_at, reply="Four.", idle_s=300.0, follow_up_vad=None,
           said="hey jarvis what is two plus two"):
    asked: list[str] = []

    class Responder:
        def respond(self, transcript, cancel):
            asked.append(transcript.text)
            return iter((reply,))

    class Transcriber:
        def transcribe(self, audio, final=False):
            return Transcript(text=said, is_final=final, confidence=0.9)

    speaker = _Speaker()
    pipeline = VoicePipeline(
        wake=ScriptedWake(list(wake_at)), vad=ScriptedVAD(SPEAKING),
        barge_vad=ScriptedVAD(set()), transcriber=Transcriber(),
        responder=Responder(), tts=StreamingTTS(SilentSynthesizer()),
        speaker=speaker, conversation_idle_s=idle_s,
        follow_up_vad=follow_up_vad)
    pipeline.test_speaker = speaker
    pipeline.asked = asked
    return pipeline


def _utterance(pipeline, count=140, start=0):
    """Push one spoken utterance followed by enough silence to commit."""
    for i in range(start, start + count):
        pipeline.push(Frame(samples=np.zeros(FRAME_SAMPLES, dtype=np.float32),
                            index=i))


def _ungated(pipeline, timeout=3.0):
    """Wait out the post-playback gate tail.

    A microphone delivers a frame every 16ms, so the 400ms tail has long
    passed by the time a real user speaks again. These tests push 140
    frames in microseconds, so without this the whole next utterance lands
    inside the tail and is swallowed — an artefact of the harness, not of
    the pipeline.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not getattr(pipeline._wake, "_gated", False):
            time.sleep(0.05)
            if not getattr(pipeline._wake, "_gated", False):
                return True
        time.sleep(0.02)
    return False


def _wait_for(pipeline, turns, timeout=8.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if len(pipeline.results) >= turns:
            return True
        time.sleep(0.02)
    return False


def test_a_spoken_turn_runs_end_to_end_from_frames():
    """Wake, endpoint, strip, answer, speak — through the public entry point."""
    pipeline = _build(wake_at=[2])
    _utterance(pipeline)

    assert _wait_for(pipeline, 1), "no turn completed"

    # Speculation is allowed to run more than once for one utterance — that
    # is what it is for, and the pipeline counts the cancelled ones. So this
    # asserts what every ask must look like rather than how many there were;
    # asserting the count made the test fail about one run in six, which is
    # a worse outcome than not testing the count at all.
    assert pipeline.asked, "the model was never asked"
    for asked in pipeline.asked:
        assert asked == "what is two plus two", (
            f"the model was asked {asked!r} — the wake phrase leaked")
    assert pipeline.results[0].spoken == "Four."
    assert pipeline.results[0].trigger == "wake_word"
    assert pipeline.test_speaker.played, "the turn was mute"


def test_the_second_thing_the_user_says_is_answered_too():
    """The regression that looked like a wake-word fault.

    Turn one held its completion flag into turn two, where `_speak` saw it
    and gave up before the new answer existed. Every turn after the first
    spoke the nothing-generated line, which is indistinguishable from a wake
    word that never registered — so the bug was reported as "I have to say
    hey jarvis twice".
    """
    pipeline = _build(wake_at=[2, 202])
    _utterance(pipeline)
    assert _wait_for(pipeline, 1), "turn 1 never finished"
    assert _ungated(pipeline), "the gate never reopened after playback"
    _utterance(pipeline, start=200)
    assert _wait_for(pipeline, 2), "turn 2 never finished"

    first, second = pipeline.results
    assert first.spoken == second.spoken == "Four.", (
        f"turn 1 said {first.spoken!r}, turn 2 said {second.spoken!r}")


def test_a_follow_up_needs_no_wake_word_and_then_the_window_lapses():
    """One wake word buys a conversation, not a single question."""
    follow_up = ScriptedVAD(set(range(0, 500)))
    pipeline = _build(wake_at=[2], follow_up_vad=follow_up)

    _utterance(pipeline)
    assert _wait_for(pipeline, 1), "turn 1 never finished"
    assert pipeline._follow_up.is_open(time.monotonic())
    assert _ungated(pipeline), "the gate never reopened after playback"

    # Silence the wake detector: anything that happens now is conversation.
    pipeline._wake._fire_at = set()
    _utterance(pipeline, start=200)
    assert _wait_for(pipeline, 2), "a follow-up without a wake word was ignored"
    assert pipeline.results[1].trigger == "follow_up"
    assert pipeline.results[1].spoken == "Four."

    # Once the window lapses, speech alone is no longer enough.
    pipeline._follow_up.close()
    _utterance(pipeline, start=400)
    assert not _wait_for(pipeline, 3, timeout=1.5), (
        "a lapsed window still answered without a wake word")


def test_jarvis_does_not_answer_its_own_voice():
    """The failure conversation mode makes possible.

    The wake detector has always been gated during playback. The follow-up
    window was not, and once speaking alone is enough to start a turn, an
    ungated window hears the assistant through the microphone and replies to
    it — then replies to that. The loop only ends when the user kills it.
    """
    # A VAD that always hears speech: if the gate is the only thing standing
    # between playback and a turn, this finds out.
    follow_up = ScriptedVAD(set(range(0, 5000)))
    pipeline = _build(wake_at=[2], follow_up_vad=follow_up)

    _utterance(pipeline)
    assert _wait_for(pipeline, 1), "turn 1 never finished"

    # While gated, no amount of "speech" may start anything.
    pipeline._gate_listening(True)
    pipeline._wake._fire_at = set()
    _utterance(pipeline, start=200)
    assert not _wait_for(pipeline, 2, timeout=1.5), (
        "a gated follow-up window answered the assistant's own voice")

    # The pause must not have cost the user their conversation.
    assert pipeline._follow_up.is_open(time.monotonic()), (
        "playback closed the window instead of pausing it")

    # And once playback ends, the window works again.
    pipeline._gate_listening(False)
    _utterance(pipeline, start=400)
    assert _wait_for(pipeline, 2), "the window did not resume after playback"
    assert pipeline.results[1].trigger == "follow_up"


def test_jarvis_does_not_read_its_own_tool_calls_out_loud():
    """A voice turn streams into the TTS before the final reply exists.

    `strip_tool_debris` cleans the reply, which is why the web UI looks
    fine, but nothing filtered the stream — so a spoken turn that called a
    tool recited its own JSON: "tool name fs dot search args root slash
    Users". The filter has to be incremental, because "<to" and "ol>" turn
    up in separate chunks.
    """
    from jarvis.voice.responder import SpokenStream

    def spoken(parts):
        s = SpokenStream()
        return "".join(s.feed(p) for p in parts) + s.flush()

    # Split anywhere, including through the tag itself.
    assert spoken(["Let me check. <to", 'ol>{"name": "fs.read"}</to',
                   "ol> It is 7421."]) == "Let me check.  It is 7421."
    assert spoken(['<tool>{"name": "x"}</tool>Done.']) == "Done."
    assert spoken(["a", "<", "t", "o", "o", "l", ">", "x", "<", "/tool>", "b"]) == "ab"

    # An unclosed call is debris, not speech. The model does this.
    assert spoken(['Checking <tool>{"name": "fs']) == "Checking "

    # Ordinary text, including angle brackets that are not a tag, survives.
    assert spoken(["The capital is Paris."]) == "The capital is Paris."
    assert spoken(["5 < 7 and 9 > 3"]) == "5 < 7 and 9 > 3"
    assert spoken(["one ", "two ", "three"]) == "one two three"

    # Two calls in one turn.
    assert spoken(["<tool>{}</tool>mid<tool>{}</tool>end"]) == "midend"


def test_the_responder_itself_filters_what_it_yields():
    """Testing SpokenStream alone passed while the wiring was reverted.

    The same gap as testing a fallback line without testing the call site:
    the filter can be perfect and still never be reached. This drives the
    real AgentResponder and listens to what comes out of it.
    """
    from jarvis.voice.responder import AgentResponder

    class Agent:
        """Streams the way a real tool-calling turn does, in pieces."""

        def respond(self, text, turn, *, on_chunk=None, on_step=None,
                    task=None):
            for piece in ("Checking that. <to", 'ol>{"name": "fs.read", ',
                          '"args": {}}</to', "ol> The answer is 7421."):
                if on_chunk:
                    on_chunk(piece)
            return type("R", (), {"reply": "The answer is 7421."})()

    responder = AgentResponder(Agent(), lambda: object())
    import threading
    said = "".join(responder.respond(
        type("T", (), {"text": "what is the code"})(), threading.Event()))

    assert "<tool>" not in said and "fs.read" not in said, (
        f"the speaker was handed tool syntax: {said!r}")
    assert "7421" in said, f"the answer was lost: {said!r}"
