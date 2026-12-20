"""Which voice speaks, and what a spoken reply is allowed to look like.

"Sounds like a human" is two separate problems and these tests cover both.
The voice is one: the system default is Samantha in compact quality, and
picking anything else is most of the perceived difference. The writing is
the other: a reply full of bullet points and file paths sounds like a
machine no matter who reads it aloud.
"""

from __future__ import annotations

import pytest

from jarvis.voice import voices
from jarvis.voice.cloudtts import CloudTTS
from jarvis.voice.tts import SilentSynthesizer

pytest.importorskip("AVFoundation")


# -- picking a voice -------------------------------------------------------

def test_the_novelty_voices_are_never_offered():
    """`speechVoices()` returns Zarvox, Bahh, Organ and friends alongside
    the real ones. Any ranking that sorts by quality alone can land on a
    singing robot, because they report the same quality as everything
    else."""
    offered = {v.name for v in voices.available("en")}
    for joke in ("Zarvox", "Bahh", "Organ", "Cellos", "Jester", "Bubbles"):
        assert joke not in offered, joke


def test_a_real_voice_is_found_at_all():
    assert voices.available("en"), "no English voices on this machine"
    assert voices.resolve() is not None


def test_the_default_is_not_the_system_default():
    """The whole point. voiceWithLanguage_("en-US") returns Samantha in
    compact quality; if resolve() returns the same thing, nothing was
    gained and the module is decoration."""
    import AVFoundation

    system = AVFoundation.AVSpeechSynthesisVoice.voiceWithLanguage_("en-US")
    chosen = voices.resolve("", "en-US")
    assert chosen is not None
    if system is not None:
        assert chosen.identifier != str(system.identifier()), (
            "resolve() picked the system default, which is the voice this "
            "module exists to stop using")


def test_a_voice_can_be_asked_for_by_name():
    named = voices.resolve("Rishi", "en-US")
    assert named is not None and named.name == "Rishi"


def test_an_unknown_name_falls_back_rather_than_failing():
    """A wrong-sounding voice is a much better failure than no speech."""
    assert voices.resolve("Nonexistent Voice", "en-US") is not None


def test_asking_for_an_uninstalled_voice_is_detectable():
    """The trap this module exists around.

    voiceWithIdentifier_ returns the *default* rather than nil when the
    identifier is not installed, so code that checks for nil gets
    Samantha while believing it got what it asked for. The only safe
    check is comparing the identifier that comes back.
    """
    import AVFoundation

    missing = "com.apple.speech.synthesis.voice.DefinitelyNotInstalled"
    got = AVFoundation.AVSpeechSynthesisVoice.voiceWithIdentifier_(missing)
    if got is not None:
        assert str(got.identifier()) != missing, (
            "this machine failed the identifier honestly — the trap may be "
            "gone, but the check costs nothing")


def test_the_synthesizer_actually_uses_the_voice_it_resolved():
    from jarvis.voice.tts import AVSpeechSynthesizer

    synth = AVSpeechSynthesizer(voice="Rishi")
    assert synth.voice is not None and synth.voice.name == "Rishi"


def test_a_language_tag_and_a_name_are_told_apart():
    """Matched by shape, not length. "Rishi" is five characters and is not
    a language tag; guessing by length said it was."""
    from jarvis.voice.tts import AVSpeechSynthesizer

    assert AVSpeechSynthesizer(voice="en-GB").voice.language == "en-GB"
    assert AVSpeechSynthesizer(voice="Rishi").voice.name == "Rishi"


def test_advice_is_given_only_when_there_is_something_to_install():
    advice = voices.better_is_installable("en")
    installed = voices.available("en")
    better = any(v.quality in ("premium", "enhanced") for v in installed)
    assert bool(advice) is not better


# -- the cloud path --------------------------------------------------------

def test_cloud_tts_refuses_to_exist_without_a_fallback():
    """A cloud synthesizer with no fallback is a single point of failure
    for the assistant's ability to say anything."""
    with pytest.raises(ValueError):
        CloudTTS(None)


def test_no_key_means_the_local_voice_speaks_not_silence():
    cloud = CloudTTS(SilentSynthesizer(), provider="openai", api_key="")
    assert cloud.fell_back_because == "no API key set"
    assert len(cloud.synthesize("hello")) > 0


def test_a_vendor_failure_falls_back_and_records_why(monkeypatch):
    cloud = CloudTTS(SilentSynthesizer(), provider="openai", api_key="sk-not-real")

    def explode(text):
        raise TimeoutError("vendor took too long")

    monkeypatch.setattr(cloud, "_fetch", explode)
    audio = cloud.synthesize("say something")
    assert len(audio) > 0, "went silent instead of falling back"
    assert "TimeoutError" in cloud.fell_back_because


def test_empty_vendor_audio_also_falls_back(monkeypatch):
    """A 200 with nothing in it is the failure that looks like success."""
    import numpy as np

    cloud = CloudTTS(SilentSynthesizer(), provider="openai", api_key="sk-not-real")
    monkeypatch.setattr(cloud, "_fetch", lambda text: np.zeros(0, dtype=np.float32))
    assert len(cloud.synthesize("hello")) > 0
    assert "no audio" in cloud.fell_back_because


def test_warming_does_not_call_the_vendor(monkeypatch):
    """Warm-up pays a one-off cost before the user is waiting. A cloud
    call has no one-off cost, so warming it spends money and latency for
    nothing — but the local path still needs its real warm-up."""
    cloud = CloudTTS(SilentSynthesizer(), provider="openai", api_key="sk-not-real")
    called = []
    monkeypatch.setattr(cloud, "_fetch", lambda text: called.append(text))
    cloud.warm()
    assert called == []


# -- how a spoken reply is written -----------------------------------------

def test_the_spoken_style_reaches_the_model_on_a_voice_turn(tmp_path):
    """Asserting the constant's contents would pass just as happily if
    nothing ever attached it to a request. This captures the system
    message the provider is actually handed."""
    from jarvis.agent import Agent
    from jarvis.audit import AuditLog
    from jarvis.broker import Broker
    from jarvis.config import PolicyConfig
    from jarvis.device import host
    from jarvis.llm import Message
    from jarvis.llm.router import Router, Task
    from jarvis.provenance import TurnContext
    from jarvis.settings import Settings

    seen: list[list[Message]] = []

    class Capturing:
        name = "capture"
        model = "capture"
        supports_tools = False

        def available(self):
            return True, ""

        def generate(self, messages, tools=None, **kwargs):
            from jarvis.llm.base import Chunk

            seen.append(list(messages))
            yield Chunk("done")
            yield Chunk("", done=True)

    settings = Settings()
    config = PolicyConfig(policy_path=tmp_path / "p.toml",
                          audit_path=tmp_path / "audit.jsonl", roots=[tmp_path])
    broker = Broker(config, audit=AuditLog(config.audit_path))
    router = Router(available=frozenset(), fallback_provider="capture",
                    fallback_model="capture")

    def system_text_for(task):
        seen.clear()
        agent = Agent(settings, broker, Capturing(), (), router=router)
        agent.respond("what is on today", TurnContext(user_present=True, device=host()),
                      task=task)
        assert seen, "the provider was never called"
        return "\n".join(m.content for m in seen[0] if m.role == "system")

    spoken = system_text_for(Task.VOICE)
    written = system_text_for(Task.CHAT)

    assert "spoken aloud" in spoken, "voice turn did not get the spoken style"
    assert "spoken aloud" not in written, (
        "a typed turn was told to write for speech")
    for rule in ("bullet", "markdown"):
        assert rule in spoken


# -- what never reaches the user's ears ------------------------------------

@pytest.mark.parametrize("raw,expected", [
    ('To keep a battery healthy, charge between 20 and 80 percent. '
     '<tool>{"name": "battery_life", "args": {"p": "20"',
     'To keep a battery healthy, charge between 20 and 80 percent.'),
    ('Here you go. <tool>{"name": "x", "args": {}}</tool>', 'Here you go.'),
    ('{"type":"function","name":"gui_type_text","parameters{"type":"string"}}', ''),
    ('A normal answer with a brace { in it.', 'A normal answer with a brace { in it.'),
    ('The cheapest is 412 pounds.', 'The cheapest is 412 pounds.'),
])
def test_tool_call_wreckage_never_reaches_the_reply(raw, expected):
    """Small local models answer and then start writing a tool call into
    the prose, usually naming a tool that does not exist and usually
    without closing it. On screen that reads as a malfunction. Spoken, the
    synthesizer recites the JSON — punctuation and all — which is the
    least human thing this assistant could possibly do.

    The last two cases are the ones that matter for a stripper like this:
    it must not eat ordinary text containing a brace, or a plain sentence.
    """
    from jarvis.agent import strip_tool_debris

    assert strip_tool_debris(raw) == expected


def test_an_answer_that_was_only_wreckage_does_not_become_silence(tmp_path):
    """Stripping can empty a reply. A voice assistant that says nothing is
    a worse bug than one that says something clumsy, so the turn must still
    produce words."""
    from jarvis.agent import Agent
    from jarvis.audit import AuditLog
    from jarvis.broker import Broker
    from jarvis.config import PolicyConfig
    from jarvis.device import host
    from jarvis.llm.base import Chunk
    from jarvis.llm.router import Router, Task
    from jarvis.provenance import TurnContext
    from jarvis.settings import Settings

    class AllDebris:
        name = model = "debris"
        supports_tools = False

        def available(self):
            return True, ""

        def generate(self, messages, tools=None, **kwargs):
            yield Chunk('{"type":"function","name":"nope","parameters{"a":"b"}}')
            yield Chunk("", done=True)

    config = PolicyConfig(policy_path=tmp_path / "p.toml",
                          audit_path=tmp_path / "a.jsonl", roots=[tmp_path])
    agent = Agent(Settings(), Broker(config, audit=AuditLog(config.audit_path)),
                  AllDebris(), (),
                  router=Router(available=frozenset(),
                                fallback_provider="debris", fallback_model="debris"))
    out = agent.respond("hello", TurnContext(user_present=True, device=host()),
                        task=Task.VOICE)

    reply = (out.reply or "").strip()
    assert reply, "the turn produced no words at all"
    assert '"parameters' not in reply and "<tool>" not in reply, reply
