"""Text to speech: streaming, sentence-chunked, first chunk before the last token.

The requirement is that audio starts before the response exists. That rules
out the obvious implementation — collect the response, synthesize it, play it
— because its latency is (LLM total) + (TTS total), and both scale with
length. A three-sentence answer would take twice as long to start as a
one-sentence answer, which is backwards: longer answers should not be slower
to *begin*.

So the unit is the sentence. Tokens accumulate until a sentence boundary, that
sentence is synthesized while the model is still producing the next one, and
its audio is handed to playback. Start latency becomes (LLM time to first
sentence) + (TTS time for one short sentence), and stops scaling with the
length of the answer entirely.

## Warm-up is mandatory, and this is measured

On this machine, `AVSpeechSynthesizer`'s first utterance takes ~490ms and
every subsequent one takes ~19ms. That is not a warm cache being nice to us;
it is voice asset loading, and it lands on the user's first sentence of the
session — the one where they are deciding whether this thing is fast.

`warm()` runs at construction and throws the audio away. It is not optional
and it is not an optimization: without it the first turn misses the 800ms
budget on TTS alone, and no amount of work elsewhere recovers it.

## Why not `say(1)`

Measured at 840–1420ms per short sentence, dominated by process spawn and
voice load, every time, with no way to keep it warm. It is the obvious macOS
answer and it cannot meet the target. Numbers are in the README.
"""

from __future__ import annotations

import queue
import re
import threading
from dataclasses import dataclass, field
from typing import Iterable, Iterator, Protocol

TTS_SAMPLE_RATE = 22_050

_SENTENCE_END = re.compile(r"(?<=[.!?])[\"')\]]*\s")
_ABBREVIATIONS = {
    "mr.", "mrs.", "ms.", "dr.", "prof.", "sr.", "jr.", "st.", "vs.",
    "e.g.", "i.e.", "etc.", "approx.", "no.", "fig.",
}

MAX_CHUNK_CHARS = 240
"""Force a break in a sentence that never ends. A model emitting a comma-
spliced paragraph must not defer all audio until it finishes."""

MIN_CHUNK_CHARS = 12
"""Below this, wait for more. Synthesizing "Sure." on its own costs a whole
engine round-trip to say one word, and the prosody is worse than including
it with what follows."""

SENTENCE_GAP_MS = 230
"""Silence inserted between sentences, because chunking removes it.

Measured, on Jamie (en-GB, premium): one utterance of three sentences runs
8007ms, the same three synthesized separately total 7542ms. Each chunk ends
with only ~20ms of trailing silence, so the 465ms the engine would have spent
pausing at the two sentence boundaries is simply gone, and the sentences run
together like someone who never draws breath. That is most of what "it sounds
a bit off" means on an otherwise good voice.

It cannot be recovered by synthesizing more at once — the whole latency
argument in the module docstring depends on emitting a sentence as soon as it
is complete. So the pause is put back explicitly.
"""


def _ends_a_sentence(text: str) -> bool:
    """Whether a gap belongs after this chunk.

    Only real sentence endings get one. `_split_once` also breaks mid-sentence
    when a chunk reaches MAX_CHUNK_CHARS, and pausing there would insert a
    breath in the middle of a clause — worse than the run-together delivery
    this is fixing.
    """
    return text.rstrip()[-1:] in (".", "!", "?")


@dataclass(frozen=True)
class AudioChunk:
    samples: "object"
    """float32 mono at TTS_SAMPLE_RATE."""

    text: str
    index: int

    @property
    def duration_ms(self) -> float:
        return len(self.samples) * 1000.0 / TTS_SAMPLE_RATE


class Synthesizer(Protocol):
    def synthesize(self, text: str) -> "object": ...
    def warm(self) -> None: ...


def sentences(tokens: Iterable[str]) -> Iterator[str]:
    """Group a token stream into speakable chunks, emitting as early as legal.

    The generator yields the moment a boundary is seen rather than waiting for
    the stream to end — that early yield is the entire latency argument, so it
    is worth being explicit that nothing here buffers to completion.
    """
    buffer = ""
    for token in tokens:
        buffer += token
        while True:
            chunk, rest = _split_once(buffer)
            if chunk is None:
                break
            buffer = rest
            if chunk.strip():
                yield chunk.strip()
    if buffer.strip():
        yield buffer.strip()


def _split_once(buffer: str) -> tuple[str | None, str]:
    if len(buffer) >= MAX_CHUNK_CHARS:
        # No boundary in sight. Break at the last space so a word is not cut.
        cut = buffer.rfind(" ", 0, MAX_CHUNK_CHARS)
        cut = cut if cut > MIN_CHUNK_CHARS else MAX_CHUNK_CHARS
        return buffer[:cut], buffer[cut:]

    for match in _SENTENCE_END.finditer(buffer):
        end = match.end()
        candidate = buffer[:end]
        if len(candidate.strip()) < MIN_CHUNK_CHARS:
            continue
        last_word = candidate.strip().split()[-1].lower()
        if last_word in _ABBREVIATIONS:
            continue
        return candidate, buffer[end:]
    return None, buffer


_LANGUAGE_TAG = re.compile(r"[a-z]{2,3}(?:-[A-Za-z]{2,4})?")


@dataclass
class _Request:
    text: str
    done: threading.Event = field(default_factory=threading.Event)
    result: object = None
    error: BaseException | None = None


class AVSpeechSynthesizer:
    """macOS AVSpeechSynthesizer via PyObjC, buffer-callback mode.

    `writeUtterance:toBufferCallback:` hands back PCM buffers instead of
    playing them, which is what lets playback, barge-in and mic gating stay
    under this process's control rather than the OS's.

    ## The constraint that shapes the whole pipeline

    Those callbacks are delivered **only to the run loop of the thread that
    owns the synthesizer**, and in practice that has to be the main thread.
    Measured, because none of it is documented:

        synthesis on the main thread     42 ms, 114 buffers
        synthesis on a worker thread   3000 ms,   0 buffers  (timed out)

    A worker can spin `CFRunLoopRunInMode` all it likes and no callback ever
    arrives. So this class does not synthesize wherever it is called from.
    Requests from other threads are queued and executed by `pump()`, which the
    owning thread must call in a loop.

    That inverts the obvious structure: the audio pipeline cannot own the main
    thread, because the main thread belongs to the speech engine. `bench.py`
    and `jarvis voice` both run the pipeline on a background thread and leave
    the main thread pumping. Getting this backwards costs 10 seconds per
    utterance and looks like "TTS is slow" rather than "TTS never ran".
    """

    def __init__(self, voice: str = "en-US", rate: float | None = None):
        import AVFoundation

        from jarvis.voice import voices as voice_catalogue

        self._av = AVFoundation
        self._synth = AVFoundation.AVSpeechSynthesizer.alloc().init()

        # `voice` used to be passed straight to voiceWithLanguage_, which
        # returns the *system default* for that language — Samantha in
        # compact quality on a stock Mac, the voice everyone hears as "a
        # computer reading". Nothing further down this file can recover
        # from that: chunking and warm-up make speech arrive sooner, not
        # sound better.
        #
        # So `voice` is now a name or an identifier as well as a language,
        # and the catalogue picks the best installed voice rather than the
        # default one. It verifies the identifier it gets back, because
        # asking for a voice that is not installed silently returns the
        # default instead of failing (see voices.py).
        # A BCP-47-ish tag ("en", "en-US") means "best voice for this
        # region"; anything else is a name or an identifier. Matched by
        # shape rather than by length — a short display name like "Rishi"
        # is not a language tag, and guessing by length said it was.
        looks_like_language = bool(_LANGUAGE_TAG.fullmatch(voice))
        chosen = voice_catalogue.resolve(
            "" if looks_like_language else voice,
            voice if looks_like_language else "en-US")
        self.voice = chosen
        if chosen is not None:
            resolved = AVFoundation.AVSpeechSynthesisVoice.voiceWithIdentifier_(
                chosen.identifier)
            if resolved is not None and str(resolved.identifier()) == chosen.identifier:
                self._voice = resolved
            else:
                self._voice = AVFoundation.AVSpeechSynthesisVoice.voiceWithLanguage_(
                    chosen.language)
        else:
            self._voice = AVFoundation.AVSpeechSynthesisVoice.voiceWithLanguage_(voice)
        self._rate = rate
        self._owner = threading.get_ident()
        self._requests: queue.Queue[_Request] = queue.Queue()
        self._stopped = threading.Event()
        self.warm()

    def warm(self) -> None:
        """Throwaway utterance. Not optional — see the module docstring."""
        self._synthesize_here("ready")

    def synthesize(self, text: str):
        if threading.get_ident() == self._owner:
            return self._synthesize_here(text)

        request = _Request(text=text)
        self._requests.put(request)
        if not request.done.wait(timeout=15.0):
            raise TimeoutError(
                "TTS request was never served: the thread that owns the "
                "synthesizer is not calling pump(). See tts.py."
            )
        if request.error is not None:
            raise request.error
        return request.result

    def pump(self, timeout: float = 0.02) -> None:
        """Serve queued synthesis and spin the run loop. Owning thread only."""
        from CoreFoundation import CFRunLoopRunInMode, kCFRunLoopDefaultMode

        try:
            request = self._requests.get_nowait()
        except queue.Empty:
            CFRunLoopRunInMode(kCFRunLoopDefaultMode, timeout, True)
            return
        try:
            request.result = self._synthesize_here(request.text)
        except BaseException as exc:  # noqa: BLE001 - relayed to the caller
            request.error = exc
        finally:
            request.done.set()

    def run_until(self, stop: threading.Event) -> None:
        """Convenience main-thread loop."""
        while not stop.is_set():
            self.pump()

    def _synthesize_here(self, text: str):
        import time

        import numpy as np
        from CoreFoundation import CFRunLoopRunInMode, kCFRunLoopDefaultMode

        utterance = self._av.AVSpeechUtterance.speechUtteranceWithString_(text)
        if self._voice is not None:
            utterance.setVoice_(self._voice)
        if self._rate is not None:
            utterance.setRate_(self._rate)

        collected: list = []
        finished = threading.Event()

        def callback(buffer):
            try:
                frames = int(buffer.frameLength())
            except Exception:
                frames = 0
            if frames == 0:
                finished.set()
                return
            collected.append(_pcm(buffer, frames))

        self._synth.writeUtterance_toBufferCallback_(utterance, callback)

        deadline = time.monotonic() + 10.0
        while not finished.is_set() and time.monotonic() < deadline:
            CFRunLoopRunInMode(kCFRunLoopDefaultMode, 0.005, True)

        if not collected:
            return np.zeros(0, dtype=np.float32)
        return np.concatenate(collected).astype(np.float32)


def _with_leading_gap(samples):
    """Prepend SENTENCE_GAP_MS of silence. Returns `samples` unchanged if it
    is not an array this can prepend to, so test doubles stay usable."""
    import numpy as np

    try:
        gap = np.zeros(int(TTS_SAMPLE_RATE * SENTENCE_GAP_MS / 1000),
                       dtype=np.float32)
        return np.concatenate([gap, np.asarray(samples, dtype=np.float32)])
    except (TypeError, ValueError):
        return samples


def _pcm(buffer, frames: int):
    """Extract float32 mono from an AVAudioPCMBuffer."""
    import numpy as np

    channel_data = buffer.floatChannelData()
    if channel_data is None:
        return np.zeros(0, dtype=np.float32)
    pointer = channel_data[0]
    return np.frombuffer(
        pointer.as_buffer(frames * 4), dtype=np.float32, count=frames
    ).copy()


class SilentSynthesizer:
    """Produces silence proportional to the text. Deterministic tests.

    Duration tracks length so playback, barge-in and gating can be tested
    against realistic timing without a sound card or a voice model.
    """

    def __init__(self, ms_per_char: float = 55.0):
        self.ms_per_char = ms_per_char
        self.spoken: list[str] = []

    def warm(self) -> None:
        pass

    def synthesize(self, text: str):
        import numpy as np

        self.spoken.append(text)
        samples = int(TTS_SAMPLE_RATE * len(text) * self.ms_per_char / 1000.0)
        return np.zeros(max(1, samples), dtype=np.float32)


class StreamingTTS:
    """Sentence-chunks a token stream and synthesizes on a worker thread.

    Synthesis runs off the token-producing thread so that generation is never
    blocked waiting for audio — otherwise a slow synthesizer would throttle
    the LLM and the pipeline would run at the speed of its slowest stage
    instead of overlapping them.
    """

    def __init__(self, synthesizer: Synthesizer, *, max_queued: int = 8):
        self._synth = synthesizer
        self._max_queued = max_queued

    def stream(self, tokens: Iterable[str], *, cancel: threading.Event | None = None
               ) -> Iterator[AudioChunk]:
        cancel = cancel or threading.Event()
        out: queue.Queue = queue.Queue(maxsize=self._max_queued)
        sentinel = object()

        def worker() -> None:
            index = 0
            gap_due = False
            try:
                for sentence in sentences(tokens):
                    if cancel.is_set():
                        break
                    samples = self._synth.synthesize(sentence)
                    if cancel.is_set():
                        break
                    if gap_due:
                        samples = _with_leading_gap(samples)
                    gap_due = _ends_a_sentence(sentence)
                    out.put(AudioChunk(samples=samples, text=sentence, index=index))
                    index += 1
            except Exception as exc:  # surfaced to the consumer, not swallowed
                out.put(exc)
            finally:
                out.put(sentinel)

        thread = threading.Thread(target=worker, name="tts", daemon=True)
        thread.start()
        while True:
            item = out.get()
            if item is sentinel:
                return
            if isinstance(item, Exception):
                raise item
            if cancel.is_set():
                return
            yield item
