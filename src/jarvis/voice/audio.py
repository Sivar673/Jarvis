"""Audio transport: frames in, frames out, and the clock they share.

Everything downstream consumes 16 kHz mono float32 frames of a fixed size.
Fixing that here rather than per-stage matters more than it looks: silero-VAD
wants 512-sample frames at 16 kHz, openWakeWord wants 1280, and faster-whisper
wants arbitrary-length float32. If each stage resampled for itself the
pipeline would carry three resamplers and three sources of drift.

The frame size below is the greatest common divisor of what the models want,
so a frame can be fanned out to every consumer without buffering games.

## Why a ring buffer rather than a queue

Wake-word detection is retrospective: by the time the detector fires, the
first syllables of the command are already gone. A queue that stages consume
destructively would lose them, and the user would say "Jarvis, what's the
weather" and be transcribed as "the weather". The ring keeps the recent past,
so on detection the pipeline rewinds `PREROLL_MS` and hands STT the audio that
was already spoken.

That preroll is worth real latency: without it, the first thing the user does
after being misheard is repeat themselves, which costs a whole turn.
"""

from __future__ import annotations

import threading
from collections import deque
from dataclasses import dataclass
from typing import Callable, Iterator, Protocol

SAMPLE_RATE = 16_000
FRAME_SAMPLES = 256
"""16 ms at 16 kHz. Divides both 512 (silero) and 1280 (openWakeWord)."""

FRAME_MS = FRAME_SAMPLES * 1000 // SAMPLE_RATE
PREROLL_MS = 1_500
"""How much pre-detection audio STT gets. Covers a wake word plus a fast
first word — people start the command before the detector has fired."""

RING_MS = 30_000


class Frames(Protocol):
    """Anything that yields fixed-size float32 frames until stopped."""

    def frames(self) -> Iterator["Frame"]: ...
    def stop(self) -> None: ...


@dataclass(frozen=True)
class Frame:
    samples: "object"
    """numpy float32 array of FRAME_SAMPLES, mono, in [-1, 1]."""

    index: int
    """Monotonic frame counter since capture started. The pipeline's clock.

    Timestamps are derived from this rather than from wall clock, so a stage
    that stalls does not silently shift where in the audio it thinks it is.
    """

    @property
    def start_ms(self) -> float:
        return self.index * FRAME_MS


class RingBuffer:
    """Fixed-capacity history of recent frames, safe across threads.

    Positions are the ring's own monotonic counter, **not** `Frame.index`.
    Frame indices restart whenever a new capture source starts, so a slice
    keyed on them silently includes every earlier session's audio — which
    presents as the transcript of turn three containing turns one and two.
    (Found by a bench run, not by review.) The ring counter never restarts
    for the life of the buffer, so a position means one thing forever.
    """

    def __init__(self, capacity_ms: int = RING_MS):
        self._frames: deque[tuple[int, Frame]] = deque(
            maxlen=max(1, capacity_ms // FRAME_MS)
        )
        self._next = 0
        self._lock = threading.Lock()

    def append(self, frame: Frame) -> int:
        """Store a frame and return its position."""
        with self._lock:
            position = self._next
            self._next += 1
            self._frames.append((position, frame))
            return position

    @property
    def position(self) -> int:
        with self._lock:
            return self._next

    def since(self, position: int) -> list[Frame]:
        with self._lock:
            return [f for pos, f in self._frames if pos >= position]

    def tail_ms(self, ms: int) -> list[Frame]:
        count = max(1, ms // FRAME_MS)
        with self._lock:
            return [f for _, f in list(self._frames)[-count:]]

    def __len__(self) -> int:
        with self._lock:
            return len(self._frames)


def concat(frames: list[Frame]):
    """Join frames into one array for a model that wants a whole utterance."""
    import numpy as np

    if not frames:
        return np.zeros(0, dtype=np.float32)
    return np.concatenate([f.samples for f in frames]).astype(np.float32)


def rms(samples) -> float:
    import numpy as np

    if len(samples) == 0:
        return 0.0
    return float(np.sqrt(np.mean(np.square(samples, dtype=np.float64))))


class MicrophoneSource:
    """Live capture via sounddevice/PortAudio.

    The callback does no work beyond handing the frame off. Anything
    expensive in a PortAudio callback shows up as dropped input, which is
    heard as clipped first syllables — the same symptom as a bad wake word,
    and much harder to diagnose.
    """

    def __init__(self, device: int | None = None):
        self.device = device
        self._queue: deque = deque(maxlen=256)
        self._event = threading.Event()
        self._stop = threading.Event()
        self._index = 0
        self._stream = None

    def frames(self) -> Iterator[Frame]:
        import numpy as np
        import sounddevice as sd

        def callback(indata, _frames, _time, status):  # pragma: no cover - hw
            if status:
                pass  # over/underflow; the frame is still usable
            self._queue.append(np.copy(indata[:, 0]))
            self._event.set()

        self._stream = sd.InputStream(
            samplerate=SAMPLE_RATE, channels=1, dtype="float32",
            blocksize=FRAME_SAMPLES, device=self.device, callback=callback,
        )
        with self._stream:
            while not self._stop.is_set():
                if not self._queue:
                    self._event.wait(timeout=0.1)
                    self._event.clear()
                    continue
                samples = self._queue.popleft()
                frame = Frame(samples=samples, index=self._index)
                self._index += 1
                yield frame

    def stop(self) -> None:
        self._stop.set()
        self._event.set()


class ArraySource:
    """Deterministic source over a fixed array. The testing workhorse.

    Real-time pacing is off by default: tests want the pipeline's logic, not
    its wall-clock behaviour, and a test that sleeps through 4 seconds of
    audio is a test nobody runs. `realtime=True` restores pacing for latency
    measurement, where the whole point is wall clock.
    """

    def __init__(self, samples, *, realtime: bool = False):
        import numpy as np

        self._samples = np.asarray(samples, dtype=np.float32)
        self._realtime = realtime
        self._stop = threading.Event()

    def frames(self) -> Iterator[Frame]:
        import time

        import numpy as np

        total = len(self._samples) // FRAME_SAMPLES
        began = time.monotonic()
        for index in range(total):
            if self._stop.is_set():
                return
            chunk = self._samples[index * FRAME_SAMPLES:(index + 1) * FRAME_SAMPLES]
            if self._realtime:
                due = began + (index * FRAME_MS / 1000.0)
                delay = due - time.monotonic()
                if delay > 0:
                    time.sleep(delay)
            yield Frame(samples=np.ascontiguousarray(chunk), index=index)

    def stop(self) -> None:
        self._stop.set()


class Tee:
    """Fan one frame stream out to several consumers.

    Wake word, VAD, STT and the barge-in detector all need every frame. Each
    getting its own capture stream would mean four PortAudio streams competing
    for one device, which on macOS silently gives some of them silence.
    """

    def __init__(self, source: Frames):
        self._source = source
        self._sinks: list[Callable[[Frame], None]] = []
        self.ring = RingBuffer()

    def subscribe(self, sink: Callable[[Frame], None]) -> None:
        self._sinks.append(sink)

    def pump(self) -> None:
        for frame in self._source.frames():
            self.ring.append(frame)
            for sink in self._sinks:
                sink(frame)

    def stop(self) -> None:
        self._source.stop()
