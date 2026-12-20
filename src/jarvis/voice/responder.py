"""The seam between the agent and the voice loop.

Everything the voice pipeline needs has existed for a while — wake word,
endpointing, streaming transcription, barge-in, spoken approvals — and so has
the agent. Nothing joined them, which is why `jarvis voice` did not exist and
`VoicePipeline` was only ever built in a benchmark.

The join is awkward in exactly one way, and this module is that awkwardness
kept in one place.

`Agent.respond` is blocking and callback-driven: you hand it `on_chunk` and
it returns when the turn is over. `Responder.respond` is a generator that
must yield tokens as they arrive and stop promptly when `cancel` is set,
because the thing that sets `cancel` is the user interrupting out loud, and
an assistant that keeps talking over you for another two sentences is worse
than one that is slow.

Inverting one into the other needs a thread and a queue. There is no way
around it short of making the agent a generator, which would change every
other caller for the benefit of this one.

## Cancellation is cooperative, and honest about it

Setting `cancel` stops *this generator* immediately: the consumer stops
receiving tokens and the speaker falls silent, which is what the user asked
for by speaking. It does not abort the agent's turn. A tool call already in
flight runs to completion, and the model keeps generating into a queue
nobody reads until it finishes.

That is a deliberate choice rather than an oversight. A half-executed tool
call is a worse object than a wasted one: the broker's audit chain records
intentions that completed, and tearing a turn down mid-dispatch would leave
entries whose outcome nobody can state. Wasting the tail of a model response
costs tokens and nothing else.

The thread is a daemon so a wasted turn cannot keep the process alive at
exit.
"""

from __future__ import annotations

import queue
import threading
from collections.abc import Iterator
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover
    from jarvis.agent import Agent
    from jarvis.provenance import TurnContext

__all__ = ["AgentResponder"]

_DONE = object()


class SpokenStream:
    """Keeps tool syntax out of the loudspeaker.

    `strip_tool_debris` cleans the *final* reply, but a voice turn does not
    wait for the final reply — it streams chunks straight into the TTS so the
    first sentence is audible before the last token exists. Nothing filtered
    that stream, so a turn that called a tool read its own JSON out loud:
    "tool name fs dot search args root slash Users..."

    The filtering has to be incremental, because a chunk boundary can fall
    anywhere: "<to" and "ol>" arrive as separate chunks often enough that a
    plain `replace` on each chunk sees neither. So a tail that could still
    become an opening tag is held back until the next chunk settles it.
    """

    OPEN = "<tool>"
    CLOSE = "</tool>"

    def __init__(self):
        self._held = ""
        self._suppressing = False

    def feed(self, text: str) -> str:
        """The speakable part of `text`, given everything fed before it."""
        self._held += text
        out = []
        while self._held:
            if self._suppressing:
                end = self._held.find(self.CLOSE)
                if end < 0:
                    # Still inside a call. Keep only enough to recognise a
                    # closing tag split across the boundary.
                    self._held = self._held[-(len(self.CLOSE) - 1):]
                    break
                self._held = self._held[end + len(self.CLOSE):]
                self._suppressing = False
                continue

            start = self._held.find(self.OPEN)
            if start >= 0:
                out.append(self._held[:start])
                self._held = self._held[start + len(self.OPEN):]
                self._suppressing = True
                continue

            # No tag in hand. Emit everything except a tail that could still
            # grow into one.
            keep = 0
            for n in range(min(len(self.OPEN) - 1, len(self._held)), 0, -1):
                if self.OPEN.startswith(self._held[-n:]):
                    keep = n
                    break
            if keep:
                out.append(self._held[:-keep])
                self._held = self._held[-keep:]
            else:
                out.append(self._held)
                self._held = ""
            break
        return "".join(out)

    def flush(self) -> str:
        """Whatever is left that is safe to say.

        A held tail is only held because it might have become a tag. At the
        end of a turn it did not, so it is ordinary text — unless we are
        mid-call, in which case the model never closed the tag and the
        remainder is debris.
        """
        if self._suppressing:
            self._held = ""
            return ""
        tail, self._held = self._held, ""
        return tail


class AgentResponder:
    """Adapts `Agent` to the pipeline's `Responder` protocol.

    `new_turn` is a callable rather than a `TurnContext` because a voice
    session is many turns and each needs its own: taint does not carry from
    one spoken request to the next, and reusing a context would mean a
    document read aloud at breakfast still constrained what could be done at
    lunch.
    """

    def __init__(self, agent: "Agent", new_turn, *,
                 on_step=None, chunk_timeout: float = 0.1):
        self._agent = agent
        self._new_turn = new_turn
        self._on_step = on_step
        self._chunk_timeout = chunk_timeout
        self.last_turn: Any = None

    def respond(self, transcript, cancel: threading.Event) -> Iterator[str]:
        text = getattr(transcript, "text", None) or str(transcript)
        turn: "TurnContext" = self._new_turn()
        chunks: queue.Queue = queue.Queue()
        self.last_turn = None

        spoken = SpokenStream()

        def work() -> None:
            try:
                from jarvis.llm.router import Task

                def say(chunk: str) -> None:
                    """Only the part a speaker should actually utter."""
                    audible = spoken.feed(chunk)
                    if audible:
                        chunks.put(audible)

                result = self._agent.respond(
                    text, turn,
                    on_chunk=say,
                    on_step=self._on_step,
                    # A spoken turn is latency-bound: the user is standing
                    # there waiting for sound. The router sends it to the
                    # fast model; see llm/router.py.
                    task=Task.VOICE,
                )
                self.last_turn = result
            except Exception as exc:          # noqa: BLE001
                # Spoken, not raised. A voice session that dies on a provider
                # timeout leaves the user talking to a machine that has
                # stopped listening without saying so.
                chunks.put(f"Something went wrong: {exc}")
            finally:
                tail = spoken.flush()
                if tail:
                    chunks.put(tail)
                chunks.put(_DONE)

        worker = threading.Thread(target=work, name="jarvis-voice-responder",
                                  daemon=True)
        worker.start()

        while True:
            if cancel.is_set():
                return
            try:
                item = chunks.get(timeout=self._chunk_timeout)
            except queue.Empty:
                # Back to the top so `cancel` is checked on a fixed cadence
                # rather than only when the model happens to emit. A silent
                # model must not delay an interruption.
                continue
            if item is _DONE:
                return
            yield item
