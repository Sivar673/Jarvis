"""`jarvis voice` — the entry point the voice stack never had.

Every part of this was already written and tested. What was missing was a
way to start it: `VoicePipeline` appeared in a benchmark and in tests, and
nowhere a user could reach. Asking "is Jarvis enabled for voice
conversations?" had the unsatisfying answer "yes, and no".

## The main thread belongs to the speech synthesiser

`AVSpeechSynthesizer` delivers its buffer callbacks to the run loop of the
thread that owns it, so if the pipeline runs on the main thread the speech
engine never gets to speak. The benchmark discovered this; this module
inherits the shape. The pipeline runs on a worker and the main thread pumps
the synthesiser.

That is also why Ctrl-C works: the main thread is in the pump, not blocked
inside the audio loop, so the signal arrives when it is sent.

## Loading the models takes seconds, and it says so

openWakeWord, silero-VAD and faster-whisper each load from disk. On this
machine that is a few seconds in total, paid once. Printing a line before
and after is the difference between a tool that looks hung and one that
looks busy.
"""

from __future__ import annotations

import sys
import threading
import time
from typing import Any

__all__ = ["run_voice"]

_MISSING = """Voice needs two packages that are not installed:

    pip install faster-whisper sounddevice openwakeword

They are optional on purpose — Jarvis runs without a microphone, and the
model weights are large enough that nobody should download them to use the
web app. The underlying error was:

    {error}
"""


_NO_MIC = """Jarvis could not open the microphone.

On macOS this is almost always the privacy gate rather than a broken device:
the first time a program asks for the microphone, the system shows a dialog,
and a program started from a terminal that has never been granted access
gets no dialog and no audio — the open simply never returns.

Grant it to the program running Jarvis:

    System Settings → Privacy & Security → Microphone

Terminal (or iTerm, or whichever app you launched this from) needs the
switch turned on. Then run `jarvis voice` again.

`jarvis voice --list-devices` still works without permission, which is why a
device appearing in that list does not mean Jarvis can record from it.
"""


def _microphone_opens(device: int | None, timeout: float = 6.0) -> bool:
    """Can we actually record, or will the open hang forever?

    PortAudio's blocking open cannot be cancelled, so the probe runs on a
    daemon thread and is abandoned if it does not answer. Abandoning it is
    safe precisely because it is stuck in the system call — it holds nothing
    this process needs to release, and the process can exit over the top of
    it.

    This exists because the failure it catches is silent: without it
    `jarvis voice` prints "say hey jarvis to start" and then listens to
    nothing, forever, with no error. A tool that appears to work is worse
    than one that refuses.
    """
    import sounddevice as sd

    opened = threading.Event()

    def probe() -> None:
        try:
            with sd.InputStream(device=device, channels=1, samplerate=16000,
                                dtype="int16", blocksize=1024):
                opened.set()
        except Exception:                      # noqa: BLE001
            pass

    threading.Thread(target=probe, name="jarvis-mic-probe",
                     daemon=True).start()
    return opened.wait(timeout)


def run_voice(cfg, settings, *, wake_words: list[str] | None = None,
              stt_model: str = "base.en", list_devices: bool = False,
              device: int | None = None,
              wake_threshold: float | None = None) -> int:
    """Run a spoken conversation until Ctrl-C."""
    try:
        from jarvis.voice.audio import MicrophoneSource
        from jarvis.voice.pipeline import VoicePipeline
        from jarvis.voice.playback import SoundDeviceSpeaker
        from jarvis.voice.responder import AgentResponder
        from jarvis.voice.stt import FasterWhisper
        from jarvis.voice.tts import (TTS_SAMPLE_RATE, AVSpeechSynthesizer,
                                      StreamingTTS)
        from jarvis.voice.vad import SileroVAD
        from jarvis.voice.wake import DEFAULT_THRESHOLD, OpenWakeWord
    except ImportError as exc:
        print(_MISSING.format(error=exc), file=sys.stderr)
        return 3

    if list_devices:
        import sounddevice as sd
        print(sd.query_devices())
        return 0

    # `JarvisApp` directly, not `build_app`: the voice session wants the
    # broker, the servers and the agent, and has no use for a FastAPI app
    # listening on a port it will never answer.
    if not _microphone_opens(device):
        print(_NO_MIC, file=sys.stderr)
        return 4

    from jarvis.web.app import JarvisApp

    jarvis = JarvisApp(cfg, settings)
    route = jarvis.agent.router
    if route is not None:
        print(f"voice goes to {route.route(__import__('jarvis.llm.router',
              fromlist=['Task']).Task.VOICE).describe()}", file=sys.stderr)

    words = list(wake_words or ["hey_jarvis"])
    spoken = words[0].replace("_", " ")
    print(f"loading models (wake={', '.join(words)}, stt={stt_model}) …",
          file=sys.stderr)
    started = time.monotonic()
    threshold = (wake_threshold
                 or getattr(settings, "wake_threshold", 0.0)
                 or DEFAULT_THRESHOLD)
    wake = OpenWakeWord(
        words, threshold=threshold,
        report=lambda line: print(f"  {line}", file=sys.stderr))
    # Printed every time, not only when it differs from the default. A
    # session reported threshold 0.60 while the settings file plainly held
    # 0.41 and the resolution above demonstrably returned 0.41, which is
    # not a thing anyone can debug from the outside. Saying where the
    # number came from, and from which file, turns a contradiction into a
    # fact on the next run.
    if wake_threshold:
        origin = "--wake-threshold"
    elif getattr(settings, "wake_threshold", 0.0):
        origin = f"settings.json ({getattr(settings, 'path', '?')})"
    else:
        origin = "built-in default"
    print(f"wake threshold {threshold:.2f} from {origin}", file=sys.stderr)
    vad = SileroVAD()
    barge_vad = SileroVAD()
    stt = FasterWhisper("tiny.en", stt_model)
    synth = AVSpeechSynthesizer(voice=(settings.voice_name or "en-US")
                                if settings is not None else "en-US")
    if settings is not None and settings.voice_cloud:
        from jarvis.voice.cloudtts import CloudTTS

        # Wrapped, not replaced. The local synthesizer stays the fallback
        # for every vendor failure, so a bad minute at a TTS provider
        # makes Jarvis sound synthetic rather than makes it go silent.
        synth = CloudTTS(synth, provider=settings.voice_cloud,
                         api_key=settings.voice_cloud_key,
                         voice=settings.voice_cloud_voice)
        if synth.fell_back_because:
            print(f"  cloud voice unavailable ({synth.fell_back_because}); "
                  f"using the Mac's own voice", file=sys.stderr)
    print(f"ready in {time.monotonic() - started:.1f}s", file=sys.stderr)

    def on_step(step: Any) -> None:
        name = getattr(step, "tool", None)
        if name:
            print(f"  [{name}]", file=sys.stderr)

    responder = AgentResponder(jarvis.agent, jarvis.new_turn, on_step=on_step)

    def on_turn(result: Any) -> None:
        # `.text`, not the Transcript itself: formatting the dataclass
        # printed its whole repr — confidence, audio_ms, no_speech_prob —
        # on every line of a voice session.
        said = getattr(result, "transcript", "")
        text = getattr(said, "text", said)
        if text:
            print(f"you: {text}", file=sys.stderr)
        spoken = getattr(result, "spoken", "")
        if spoken:
            print(f"jarvis: {spoken}", file=sys.stderr)

    pipeline = VoicePipeline(
        wake=wake, vad=vad, barge_vad=barge_vad, transcriber=stt,
        responder=responder, tts=StreamingTTS(synth),
        speaker=SoundDeviceSpeaker(TTS_SAMPLE_RATE),
        on_turn=on_turn,
    )

    source = MicrophoneSource(device=device)
    stop = threading.Event()

    def drive() -> None:
        try:
            pipeline.run(source)
        except Exception as exc:              # noqa: BLE001
            print(f"voice loop stopped: {exc}", file=sys.stderr)
        finally:
            stop.set()

    worker = threading.Thread(target=drive, name="jarvis-voice", daemon=True)
    worker.start()

    print(f'say "{spoken}" to start. Ctrl-C to stop.',
          file=sys.stderr)
    try:
        # The main thread pumps the speech engine: see the module docstring.
        while not stop.is_set():
            synth.pump(0.1)
    except KeyboardInterrupt:
        print("\nstopping.", file=sys.stderr)
    finally:
        # The number needed to fix an under-triggering session, printed
        # where someone will actually see it.
        if wake.peak and wake.peak < wake.threshold:
            print(f"wake never reached the threshold: best was "
                  f"{wake.peak:.2f}, needed {wake.threshold:.2f}. "
                  f"Try --wake-threshold {max(0.2, wake.peak - 0.05):.2f}",
                  file=sys.stderr)
        elif wake.near_misses:
            print(f"{wake.near_misses} near miss(es); best score "
                  f"{wake.peak:.2f} against threshold {wake.threshold:.2f}",
                  file=sys.stderr)
    return 0
