"""Cloud speech, for when the Mac's own voices are not good enough.

## Read this before turning it on

Two things are true at once, and both matter more than the better voice.

**It sends what Jarvis says to somebody else.** Everything else in this
project runs on the machine: the wake word, the transcription, the local
model. Spoken replies are the assistant's own words, but those words are
*about* the user's calendar, their files, their messages. Turning this on
moves that text off the machine to a third party. It is off by default
and it stays off unless someone sets `voice_cloud` deliberately.

**It fights the thing tts.py is built around.** That module exists to get
the first sound out inside a latency budget: `AVSpeechSynthesizer` warm
is ~40ms a sentence, measured. A network round trip is 300–800ms a
sentence, every sentence, forever — there is no warm-up that fixes it.
So this is a real trade and not a free upgrade: better voice, slower
start, every turn.

Given both, the local path stays the default and this is the opt-in.

## Falling back is the main feature

A voice assistant that goes silent because a TTS vendor had a bad minute
is worse than one that sounds synthetic, so every failure here — no key,
no network, timeout, rate limit, bad response — falls back to the local
synthesizer rather than raising. `fell_back_because` records the last
reason, so `jarvis setup` can say "configured but not working" instead of
leaving the user to wonder why it still sounds the same.
"""

from __future__ import annotations

import io
import os
import threading
import urllib.error
import urllib.request

from jarvis.voice.tts import TTS_SAMPLE_RATE

TIMEOUT = 12.0

# Per sentence. Past this, the fallback is faster than waiting.
OPENAI_URL = "https://api.openai.com/v1/audio/speech"
ELEVENLABS_URL = "https://api.elevenlabs.io/v1/text-to-speech/{voice}"


class CloudTTS:
    """A `Synthesizer` that speaks through a vendor, falling back locally.

    `local` is required rather than optional. A cloud synthesizer with no
    fallback is a single point of failure for the assistant's ability to
    say anything at all, and the constructor is the place to make that
    impossible to forget.
    """

    def __init__(self, local, *, provider: str = "openai", api_key: str = "",
                 voice: str = "", model: str = ""):
        if local is None:
            raise ValueError("CloudTTS needs a local synthesizer to fall back to")
        self.local = local
        self.provider = (provider or "").strip().casefold()
        self.api_key = api_key or os.environ.get(
            "ELEVENLABS_API_KEY" if self.provider == "elevenlabs"
            else "OPENAI_API_KEY", "")
        self.voice = voice or ("21m00Tcm4TlvDq8ikWAM" if self.provider == "elevenlabs"
                               else "alloy")
        self.model = model or ("eleven_turbo_v2_5" if self.provider == "elevenlabs"
                               else "gpt-4o-mini-tts")
        self.fell_back_because = "" if self.api_key else "no API key set"
        self._lock = threading.Lock()

    # -- Synthesizer protocol ------------------------------------------

    def warm(self) -> None:
        """Warm the *local* path only.

        Deliberately does not call the vendor. Warm-up exists to pay a
        one-off cost before the user is waiting; a cloud call has no
        one-off cost to pay, so a warm-up request would spend money and
        latency to achieve nothing. The local path still needs its real
        warm-up because it is what speaks when this fails.
        """
        self.local.warm()

    def synthesize(self, text: str):
        if not self.api_key:
            return self.local.synthesize(text)
        try:
            audio = self._fetch(text)
        except Exception as exc:                        # noqa: BLE001
            # Every failure is the same failure from here: say it anyway.
            self.fell_back_because = f"{type(exc).__name__}: {exc}"[:160]
            return self.local.synthesize(text)
        if audio is None or len(audio) == 0:
            self.fell_back_because = "vendor returned no audio"
            return self.local.synthesize(text)
        self.fell_back_because = ""
        return audio

    # -- the vendors ---------------------------------------------------

    def _fetch(self, text: str):
        if self.provider == "elevenlabs":
            url = ELEVENLABS_URL.format(voice=self.voice)
            headers = {"xi-api-key": self.api_key,
                       "Content-Type": "application/json",
                       "Accept": "audio/mpeg"}
            payload = {"text": text, "model_id": self.model,
                       "output_format": "mp3_22050_32"}
        else:
            url = OPENAI_URL
            headers = {"Authorization": f"Bearer {self.api_key}",
                       "Content-Type": "application/json"}
            payload = {"model": self.model, "voice": self.voice,
                       "input": text, "response_format": "mp3"}

        import json
        request = urllib.request.Request(
            url, data=json.dumps(payload).encode(), headers=headers,
            method="POST")
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            return _decode(response.read())


def _decode(data: bytes):
    """MP3 bytes to float32 mono at the pipeline's sample rate.

    Both vendors return compressed audio and the pipeline wants raw
    float32, so something has to decode. ffmpeg is used because
    Playwright already pulled it in (see ms-playwright/ffmpeg) and
    because adding an audio-decoding dependency for one code path is a
    poor trade.
    """
    import shutil
    import subprocess

    import numpy as np

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg not on PATH; needed to decode vendor audio")

    done = subprocess.run(
        [ffmpeg, "-loglevel", "quiet", "-i", "pipe:0",
         "-f", "f32le", "-ac", "1", "-ar", str(TTS_SAMPLE_RATE), "pipe:1"],
        input=data, capture_output=True, timeout=TIMEOUT, check=False)
    if done.returncode != 0 or not done.stdout:
        raise RuntimeError(f"ffmpeg failed to decode ({done.returncode})")
    return np.frombuffer(done.stdout, dtype=np.float32)
