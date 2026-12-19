"""The seam between the agent and the voice loop.

The interesting property is cancellation: the user interrupting out loud
must silence the assistant promptly, and must not leave a tool call torn in
half.
"""

from __future__ import annotations

import threading
import time

from jarvis.voice.responder import AgentResponder


class StubTranscript:
    def __init__(self, text: str):
        self.text = text


class SlowAgent:
    """Emits chunks on a timer so cancellation has something to interrupt."""

    def __init__(self, chunks: list[str], delay: float = 0.05):
        self.chunks = chunks
        self.delay = delay
        self.finished = threading.Event()
        self.saw: str | None = None

    def respond(self, text, turn, *, on_chunk=None, on_step=None, task=None):
        self.saw = text
        for chunk in self.chunks:
            time.sleep(self.delay)
            if on_chunk:
                on_chunk(chunk)
        self.finished.set()
        return "done"


def _turn_factory():
    made = []

    def new_turn():
        made.append(object())
        return made[-1]

    return new_turn, made


def test_it_yields_the_agents_chunks_in_order():
    agent = SlowAgent(["Your ", "email ", "is ", "x@y.z"], delay=0.0)
    new_turn, _ = _turn_factory()
    responder = AgentResponder(agent, new_turn)

    out = list(responder.respond(StubTranscript("what is my email"),
                                 threading.Event()))
    assert "".join(out) == "Your email is x@y.z"
    assert agent.saw == "what is my email"


def test_cancelling_stops_the_stream_promptly():
    agent = SlowAgent(["one ", "two ", "three ", "four ", "five "], delay=0.08)
    new_turn, _ = _turn_factory()
    responder = AgentResponder(agent, new_turn, chunk_timeout=0.01)

    cancel = threading.Event()
    got = []
    started = time.monotonic()
    for chunk in responder.respond(StubTranscript("talk"), cancel):
        got.append(chunk)
        if len(got) == 2:
            cancel.set()
    elapsed = time.monotonic() - started

    assert len(got) == 2, f"kept yielding after cancel: {got}"
    # Five chunks at 80ms is 400ms; stopping after two must not wait for them.
    assert elapsed < 0.3, f"took {elapsed:.2f}s to stop"


def test_a_cancelled_turn_still_finishes_in_the_background():
    """Documented behaviour, not an accident.

    Cancellation silences the speaker; it does not abort the agent. A
    half-executed tool call would leave the audit chain describing an
    intention whose outcome nobody can state, which is worse than a wasted
    one.
    """
    agent = SlowAgent(["a ", "b ", "c "], delay=0.05)
    new_turn, _ = _turn_factory()
    responder = AgentResponder(agent, new_turn, chunk_timeout=0.01)

    cancel = threading.Event()
    for _ in responder.respond(StubTranscript("go"), cancel):
        cancel.set()

    assert agent.finished.wait(2.0), "the agent's turn was torn down mid-flight"


def test_each_utterance_gets_its_own_turn():
    """Taint must not carry from one spoken request to the next."""
    agent = SlowAgent(["ok"], delay=0.0)
    new_turn, made = _turn_factory()
    responder = AgentResponder(agent, new_turn)

    list(responder.respond(StubTranscript("first"), threading.Event()))
    list(responder.respond(StubTranscript("second"), threading.Event()))

    assert len(made) == 2
    assert made[0] is not made[1]


def test_an_agent_that_raises_is_spoken_not_swallowed():
    class Exploding:
        def respond(self, text, turn, *, on_chunk=None, on_step=None, task=None):
            raise RuntimeError("provider timed out")

    new_turn, _ = _turn_factory()
    responder = AgentResponder(Exploding(), new_turn)
    out = "".join(responder.respond(StubTranscript("hi"), threading.Event()))
    assert "provider timed out" in out


def test_a_plain_string_transcript_works():
    agent = SlowAgent(["fine"], delay=0.0)
    new_turn, _ = _turn_factory()
    responder = AgentResponder(agent, new_turn)
    assert "".join(responder.respond("bare string", threading.Event())) == "fine"
    assert agent.saw == "bare string"
