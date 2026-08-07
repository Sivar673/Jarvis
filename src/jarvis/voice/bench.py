"""Latency harness. Real models, real clock, honest numbers.

    python -m jarvis.voice.bench --turns 5

## What is real here and what is not

Real: openWakeWord scoring the audio, silero-VAD endpointing it in real time,
faster-whisper transcribing it, AVSpeechSynthesizer synthesizing the reply.
Real wall clock throughout, with audio delivered at 1x — which matters more
than it sounds. Feeding frames as fast as the CPU allows makes the commit
silence elapse instantly, and the measured latency of a pipeline whose entire
design is "do the work during the silence" becomes meaningless.

Not real: the LLM. There is no endpoint wired up, so `SimulatedLLM` waits a
stated time-to-first-token and then emits at a stated rate. Every number
attributable to it is labelled, and the harness sweeps several TTFT values
rather than picking a flattering one. Substituting a real client is a
one-line change and the harness will then measure it.

Also not real: the microphone. Input is a synthesized utterance, not a person
in a room. That is fine for latency — the models do the same work either way
— and useless for accuracy, which this does not claim to measure.

## Why the utterance is synthesized

`say -o` produces a deterministic 16 kHz utterance that the real wake model
scores at 0.998. Using a recording would make the numbers depend on a file
nobody else has.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import threading
import time
import wave
from pathlib import Path

DEFAULT_PHRASE = "Hey Jarvis, what is the weather in San Francisco?"
DEFAULT_REPLY = (
    "It is currently sixty eight degrees and sunny in San Francisco. "
    "Winds are light from the west. "
    "There is no rain expected today."
)


def synthesize_prompt(phrase: str, path: Path) -> "object":
    """Make the test utterance with `say`, at 16 kHz mono int16."""
    import numpy as np

    if not path.exists():
        subprocess.run(
            ["say", "--data-format=LEI16@16000", "--file-format=WAVE",
             "-o", str(path), phrase],
            check=True,
        )
    with wave.open(str(path), "rb") as handle:
        raw = handle.readframes(handle.getnframes())
    return np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0


def build_input(phrase: str, cache: Path, *, lead_ms: int, tail_ms: int):
    """Silence, the utterance, then enough silence to trigger a commit."""
    import numpy as np

    speech = synthesize_prompt(phrase, cache)
    lead = np.zeros(int(16_000 * lead_ms / 1000), dtype=np.float32)
    tail = np.zeros(int(16_000 * tail_ms / 1000), dtype=np.float32)
    return np.concatenate([lead, speech, tail])


class SimulatedLLM:
    """A stand-in with an explicit, reported cost. Never silently fast."""

    def __init__(self, reply: str = DEFAULT_REPLY, *, ttft_ms: float = 350.0,
                 tokens_per_second: float = 60.0):
        self.reply = reply
        self.ttft_ms = ttft_ms
        self.tokens_per_second = tokens_per_second

    def respond(self, transcript, cancel: threading.Event):
        deadline = time.monotonic() + self.ttft_ms / 1000.0
        while time.monotonic() < deadline:
            if cancel.is_set():
                return
            time.sleep(0.005)
        gap = 1.0 / self.tokens_per_second
        for word in self.reply.split(" "):
            if cancel.is_set():
                return
            time.sleep(gap)
            yield word + " "


def run(turns: int, ttft_ms: float, *, verbose: bool,
        final_model: str = "base.en") -> "object":
    import numpy as np

    from jarvis.voice.audio import ArraySource
    from jarvis.voice.pipeline import VoicePipeline
    from jarvis.voice.playback import NullSpeaker
    from jarvis.voice.stt import FasterWhisper
    from jarvis.voice.tts import TTS_SAMPLE_RATE, AVSpeechSynthesizer, StreamingTTS
    from jarvis.voice.vad import SileroVAD
    from jarvis.voice.wake import OpenWakeWord

    load_started = time.monotonic()
    wake = OpenWakeWord(["hey_jarvis"])
    vad = SileroVAD()
    barge_vad = SileroVAD()
    stt = FasterWhisper("tiny.en", final_model)
    synth = AVSpeechSynthesizer()
    load_ms = (time.monotonic() - load_started) * 1000
    print(f"model load + warm: {load_ms:.0f} ms  (paid once at startup)\n",
          file=sys.stderr)

    samples = build_input(DEFAULT_PHRASE, Path("/tmp/jarvis_bench_prompt.wav"),
                          lead_ms=300, tail_ms=1200)

    pipeline = VoicePipeline(
        wake=wake, vad=vad, barge_vad=barge_vad, transcriber=stt,
        responder=SimulatedLLM(ttft_ms=ttft_ms),
        tts=StreamingTTS(synth),
        speaker=NullSpeaker(TTS_SAMPLE_RATE, realtime=False),
    )

    # The main thread belongs to the speech engine: AVSpeechSynthesizer only
    # delivers buffer callbacks to its owner's run loop. So the pipeline runs
    # on a worker and the main thread pumps. See tts.py.
    for turn in range(turns):
        finished = threading.Event()

        def drive() -> None:
            try:
                pipeline.run(ArraySource(samples, realtime=True))
                pipeline.wait_idle(timeout=20)
            finally:
                finished.set()

        worker = threading.Thread(target=drive, name="pipeline", daemon=True)
        worker.start()
        while not finished.is_set():
            synth.pump()
        worker.join(timeout=5)

        if verbose and pipeline.results:
            print(pipeline.results[-1].timer.report(), file=sys.stderr)

    return pipeline


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="jarvis.voice.bench")
    parser.add_argument("--turns", type=int, default=5)
    parser.add_argument("--ttft-ms", type=float, default=350.0,
                        help="simulated LLM time-to-first-token")
    parser.add_argument("--sweep", action="store_true",
                        help="run several TTFT values instead of one")
    parser.add_argument("--final-model", default="base.en")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)

    ttfts = [150.0, 350.0, 700.0] if args.sweep else [args.ttft_ms]
    for ttft in ttfts:
        print(f"\n{'=' * 66}\nsimulated LLM TTFT = {ttft:.0f} ms\n{'=' * 66}",
              file=sys.stderr)
        pipeline = run(args.turns, ttft, verbose=args.verbose,
                       final_model=args.final_model)
        print(pipeline.aggregate.report(), file=sys.stderr)
        dominant = pipeline.aggregate.dominant_stage()
        if dominant is not None:
            print(f"\ndominant stage (p95): {dominant[0]} at {dominant[1]:.1f} ms",
                  file=sys.stderr)
        transcripts = {r.transcript.text for r in pipeline.results if r.transcript}
        print(f"transcribed: {transcripts}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
