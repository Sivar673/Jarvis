"""Choosing which voice speaks, which is most of what "sounds human" means.

## The problem

`AVSpeechSynthesisVoice.voiceWithLanguage_("en-US")` returns the system
default, which on a stock Mac is Samantha in *compact* quality — the voice
everyone recognises as "a computer reading". Nothing else in the speech
path can recover from that: sentence chunking, warm-up and streaming all
make it arrive sooner, not sound better.

Three things are wrong with taking the default, and this module fixes the
first two. The third is the user's to fix and `jarvis setup` now says so.

**1. Quality is a property of the installed asset, not the voice name.**
The same voice exists as compact, enhanced and premium downloads. Premium
is a different recording entirely and is the single largest difference
available. macOS ships only compact ones until someone downloads more, so
on most machines every voice reports `default` quality and the only real
improvement is the one person at the keyboard.

**2. Half the installed voices are jokes.** `speechVoices()` returns
Zarvox, Bahh, Organ, Cellos, Jester, Bubbles and friends alongside the
real ones. Any "pick something other than the default" that ranks by
quality alone can land on a singing robot. They are excluded by name.

**3. Asking for a voice that is not installed does not fail.** This is
the trap that makes naive fallback code wrong:

    voiceWithIdentifier_("com.apple.speech.synthesis.voice.Alex")

returns **Samantha**, not nil, on a machine without Alex. So a non-nil
result does not mean the request was honoured, and code that checks for
nil silently gets the default while believing it got what it asked for.
Everything here verifies `identifier()` on the way back out.
"""

from __future__ import annotations

from dataclasses import dataclass

# AVSpeechSynthesisVoiceQuality
QUALITY_NAMES = {1: "compact", 2: "enhanced", 3: "premium"}

# Novelty and accessibility-test voices. Excluded by identifier substring
# rather than display name, because the names are localised and the
# identifiers are not.
NOVELTY = (
    "Zarvox", "Bahh", "Albert", "Fred", "Hysterical", "Organ", "Cellos",
    "Princess", "Bells", "Boing", "Bubbles", "Trinoids", "Whisper",
    "Wobble", "BadNews", "GoodNews", "Deranged", "Junior", "Ralph",
    "Kathy", "Bruce", "Agnes", "Victoria",
)

# Apple's modern voice families, best first. `ttsbundle.siri_*` are the
# Siri voices, which are noticeably more natural than the `voice.compact`
# family even at the same reported quality — they are a later generation
# of recording, and the quality field does not capture that.
FAMILIES = ("com.apple.ttsbundle.siri", "com.apple.voice", "com.apple.eloquence")


@dataclass(frozen=True)
class Voice:
    identifier: str
    name: str
    language: str
    quality: str

    def describe(self) -> str:
        return f"{self.name} ({self.language}, {self.quality})"


def _novelty(identifier: str) -> bool:
    return any(n.casefold() in identifier.casefold() for n in NOVELTY)


def _family_rank(identifier: str) -> int:
    for index, prefix in enumerate(FAMILIES):
        if identifier.startswith(prefix):
            return index
    return len(FAMILIES)


def available(language: str = "en") -> list[Voice]:
    """Installed voices for a language, best first.

    Sorted by quality, then by how modern the voice family is. Novelty
    voices are dropped entirely rather than ranked last — there is no
    circumstance in which the right answer is Zarvox.
    """
    try:
        import AVFoundation
    except ImportError:
        return []

    found = []
    for raw in AVFoundation.AVSpeechSynthesisVoice.speechVoices():
        identifier = str(raw.identifier())
        if _novelty(identifier):
            continue
        lang = str(raw.language())
        if language and not lang.casefold().startswith(language.casefold()):
            continue
        found.append(Voice(
            identifier=identifier,
            name=str(raw.name()),
            language=lang,
            quality=QUALITY_NAMES.get(int(raw.quality()), "compact"),
        ))

    order = {"premium": 0, "enhanced": 1, "compact": 2}
    found.sort(key=lambda v: (order.get(v.quality, 3), _family_rank(v.identifier)))
    return found


def resolve(requested: str = "", language: str = "en-US") -> Voice | None:
    """The voice to speak with.

    `requested` may be an identifier or a display name; an exact
    identifier is honoured only if that identifier is really what comes
    back, because of the silent-substitution trap in the module
    docstring. Anything unmatched falls through to the best installed
    voice for the language rather than erroring — a wrong-sounding voice
    is a far better failure than no speech.
    """
    choices = available(language.split("-")[0] if language else "en")

    if requested:
        for voice in choices:
            if voice.identifier == requested:
                return voice
        for voice in choices:
            if voice.name.casefold() == requested.casefold():
                return voice
        # Also allow a voice from another English region by name.
        for voice in available("en"):
            if voice.name.casefold() == requested.casefold():
                return voice

    for voice in choices:
        if voice.language.casefold() == language.casefold():
            return voice
    return choices[0] if choices else None


def better_is_installable(language: str = "en") -> str:
    """Advice for the one improvement this module cannot make itself.

    Returns an empty string when a premium or enhanced voice is already
    installed, and otherwise the sentence `jarvis setup` prints. Kept
    here beside the ranking so the advice cannot drift from the thing it
    is advising about.
    """
    installed = available(language)
    if any(v.quality in ("premium", "enhanced") for v in installed):
        return ""
    return ("every installed voice is compact quality — System Settings → "
            "Accessibility → Spoken Content → System Voice → Manage Voices, "
            "and download an English voice marked Premium")
