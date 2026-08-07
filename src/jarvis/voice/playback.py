"""Playback, barge-in, and keeping the assistant from hearing itself.

Two problems with one cause: the speaker is audible to the microphone.

**Self-triggering.** The assistant says "Hey, Jarvis here" and wakes itself.
Trivial to reproduce, and it loops. Solved by hard-gating the wake detector
during playback (wake.py) — the detector is fed nothing at all rather than
being asked to be cleverer.

**Barge-in.** The user must be able to interrupt. That means the VAD *must*
stay live during playback, which is exactly the situation the gate above
avoids. So the two get different treatment, and the difference is what this
module implements.

## Why the wake word can be gated but the VAD cannot

A wake detector must be *confident*: a false accept starts a spurious turn. A
barge-in detector must be *responsive*: a false accept stops playback, which
costs a moment of silence and nothing else, and the user simply speaks. The
error costs are not comparable, so the mechanisms should not be either.

Barge-in therefore runs a VAD against the microphone throughout playback,
with two suppressions to stop it triggering on the assistant's own voice:

  1. **Reference-power gating.** Playback samples are the reference signal.
     While loud audio is going out, the mic must exceed a multiple of the
     expected echo to count as speech. This is not AEC; it is a crude ratio
     test, and it is honest about that.

  2. **Onset debounce.** Speech must persist for `BARGE_MIN_MS` before
     playback stops, so a single echo-driven frame does not cut the
     assistant off mid-word.

## What this is not

It is not acoustic echo cancellation. There is no adaptive filter, no delay
estimation, no double-talk detector. On speakerphone at volume, in a
reverberant room, the ratio test will let echo through and the assistant will
interrupt itself. The real fix is WebRTC's APM (`webrtc-audio-processing`) or
`speexdsp`'s canceller with a proper reference tap, which needs the playback
and capture streams sample-aligned on one clock — a real piece of work, and
Phase 3's, not this one's. Headphones or a modest volume make the ratio test
adequate; a loud speaker does not. Stated in the README, not hidden here.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Protocol

from jarvis.voice.audio import FRAME_MS, Frame, rms

BARGE_MIN_MS = 140
"""How long speech must persist before it counts as an interruption."""

ECHO_RATIO = 2.5
"""Mic RMS must exceed reference RMS by this factor during playback.

Tuned by ear on a laptop speaker at moderate volume, which is to say: tuned
badly, and the right value depends on the room. It is a knob, not a constant
of nature."""

GATE_TAIL_MS = 400
"""Wake-word gate stays shut this long after playback ends — the tail of the
speaker output is still in flight to the microphone."""


class Speaker(Protocol):
    def write(self, samples) -> None: ...
    def stop(self) -> None: ...
    def drain(self) -> None: ...


@dataclass
class PlaybackState:
    playing: bool = False
    started_at: float = 0.0
    reference_rms: float = 0.0
    """RMS of what is currently going out. The barge-in detector's yardstick."""

    interrupted: bool = False
    chunks_played: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)


class SoundDeviceSpeaker:
    """Real output via PortAudio."""

    def __init__(self, sample_rate: int, *, device: int | None = None):
        self.sample_rate = sample_rate
        self._device = device
        self._stream = None
        self._lock = threading.Lock()

    def _ensure(self):
        import sounddevice as sd

        if self._stream is None:
            self._stream = sd.OutputStream(
                samplerate=self.sample_rate, channels=1, dtype="float32",
                device=self._device, blocksize=0,
            )
            self._stream.start()
        return self._stream

    def write(self, samples) -> None:
        with self._lock:
            self._ensure().write(samples.reshape(-1, 1))

    def stop(self) -> None:
        with self._lock:
            if self._stream is not None:
                self._stream.abort()
                self._stream.close()
                self._stream = None

    def drain(self) -> None:
        with self._lock:
            if self._stream is not None:
                self._stream.stop()
                self._stream.close()
                self._stream = None


class NullSpeaker:
    """Records what would have been played, in real time or instantly."""

    def __init__(self, sample_rate: int, *, realtime: bool = False):
        self.sample_rate = sample_rate
        self.realtime = realtime
        self.written: list = []
        self.stopped = False

    def write(self, samples) -> None:
        if self.stopped:
            return
        self.written.append(samples)
        if self.realtime:
            time.sleep(len(samples) / self.sample_rate)

    def stop(self) -> None:
        self.stopped = True

    def drain(self) -> None:
        pass

    @property
    def total_ms(self) -> float:
        return sum(len(s) for s in self.written) * 1000.0 / self.sample_rate


class BargeInDetector:
    """Watches the mic during playback and reports interruptions."""

    def __init__(
        self,
        vad,
        state: PlaybackState,
        *,
        on_barge_in: Callable[[], None],
        min_ms: int = BARGE_MIN_MS,
        echo_ratio: float = ECHO_RATIO,
    ):
        self._vad = vad
        self._state = state
        self._on_barge_in = on_barge_in
        self._min_ms = min_ms
        self._echo_ratio = echo_ratio
        self._speech_ms = 0.0
        self._pending: list = []
        self._buffered = 0
        self.fired = 0

    def push(self, frame: Frame) -> None:
        import numpy as np

        if not self._state.playing:
            self._speech_ms = 0.0
            return

        # Suppression 1: the mic must be meaningfully louder than the echo we
        # expect from what we are currently playing.
        mic = rms(frame.samples)
        if mic < self._state.reference_rms * self._echo_ratio:
            self._speech_ms = 0.0
            return

        self._pending.append(frame.samples)
        self._buffered += len(frame.samples)
        from jarvis.voice.vad import VAD_WINDOW

        if self._buffered < VAD_WINDOW:
            return
        joined = np.concatenate(self._pending)
        window = joined[:VAD_WINDOW].astype(np.float32)
        leftover = joined[VAD_WINDOW:]
        self._pending = [leftover] if len(leftover) else []
        self._buffered = len(leftover)

        if self._vad.probability(window) < 0.5:
            self._speech_ms = 0.0
            return

        # Suppression 2: persistence, so one stray frame does not cut a word.
        self._speech_ms += VAD_WINDOW * 1000.0 / 16_000
        if self._speech_ms >= self._min_ms:
            self._speech_ms = 0.0
            self.fired += 1
            self._on_barge_in()


class Player:
    """Owns the speaker, the playback state, and the wake gate.

    Playback happens chunk by chunk with an interrupt check between chunks
    *and* a hard `stop()` on the device, because a chunk can be seconds long
    and waiting for it to finish is not an interruption.
    """

    def __init__(
        self,
        speaker: Speaker,
        *,
        gate: Callable[[bool], None],
        state: PlaybackState | None = None,
        gate_tail_ms: int = GATE_TAIL_MS,
    ):
        self._speaker = speaker
        self._gate = gate
        self.state = state or PlaybackState()
        self._gate_tail_ms = gate_tail_ms
        self._interrupt = threading.Event()
        self._gate_timer: threading.Timer | None = None

    def interrupt(self) -> None:
        """Stop playback now. Safe to call from the audio capture thread."""
        self._interrupt.set()
        self.state.interrupted = True
        self._speaker.stop()

    def play(self, chunks, *, on_first_audio: Callable[[], None] | None = None) -> bool:
        """Play an iterable of AudioChunk. Returns False if interrupted.

        The wake gate closes *before* the first sample goes out and reopens
        after a tail, so there is no window in which the assistant's own
        speech reaches the detector.
        """
        import numpy as np

        self._interrupt.clear()
        self.state.interrupted = False
        self._cancel_gate_timer()
        self._gate(True)
        self.state.playing = True
        self.state.started_at = time.monotonic()
        first = True

        try:
            for chunk in chunks:
                if self._interrupt.is_set():
                    return False
                self.state.reference_rms = rms(chunk.samples)

                # Slice so an interrupt lands within ~20ms rather than at the
                # end of a long sentence.
                slice_len = max(1, int(self._speaker_rate() * 0.02))
                for start in range(0, len(chunk.samples), slice_len):
                    if self._interrupt.is_set():
                        return False
                    self._speaker.write(
                        np.ascontiguousarray(chunk.samples[start:start + slice_len])
                    )
                    if first:
                        first = False
                        if on_first_audio is not None:
                            on_first_audio()
                self.state.chunks_played += 1
            return True
        finally:
            self.state.playing = False
            self.state.reference_rms = 0.0
            self._schedule_gate_open()

    def _speaker_rate(self) -> int:
        return getattr(self._speaker, "sample_rate", 22_050)

    def _schedule_gate_open(self) -> None:
        self._cancel_gate_timer()
        timer = threading.Timer(self._gate_tail_ms / 1000.0, lambda: self._gate(False))
        timer.daemon = True
        self._gate_timer = timer
        timer.start()

    def _cancel_gate_timer(self) -> None:
        if self._gate_timer is not None:
            self._gate_timer.cancel()
            self._gate_timer = None

    def open_gate_now(self) -> None:
        """For tests and shutdown; skips the tail."""
        self._cancel_gate_timer()
        self._gate(False)
