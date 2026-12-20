"""User-facing app settings: which model, how autonomous, what is indexed.

Deliberately *not* in policy.toml. That file is the permission ground truth
and is protected from every tool; this one holds preferences and API keys and
changes whenever the user clicks something in the wizard. Mixing them would
mean either the wizard can rewrite policy, or the user cannot change their
model without editing a protected file. Neither is acceptable, so they are two
files with two different protections:

    policy.toml      permissions. Protected: no tool may modify it.
    settings.json    preferences and keys. Secret: no tool may read it either,
                     because it holds API keys.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_SETTINGS_PATH = Path(
    os.environ.get("JARVIS_SETTINGS", Path.home() / "Jarvis" / "settings.json")
)


@dataclass
class AutonomySettings:
    """See DECISIONS.md D2. This widens tiers; it never disables approval."""

    mode: str = "supervised"
    """supervised | copilot | autonomous. See autonomy.py."""

    enabled: bool = False
    """Off by default, and off is the honest default: the brief's "Autonomous
    Mode" is the dangerous half of the toggle, so it is opt-in."""

    auto_tier_ceiling: str = "auto"
    """The highest tier that runs without a prompt. `auto` means the normal
    posture. Set to `confirm` and confirm-tier calls stop prompting — within
    every limit below. It can never reach `never`."""

    path_prefix: str = ""
    """When set, the widening only applies to calls under this path."""

    ttl_minutes: int = 60
    """Autonomy expires. A permanent grant is one nobody remembers making."""

    max_actions: int = 25
    """Hard stop per session. Bounds a model that loops."""


@dataclass
class RagSettings:
    enabled: bool = True
    use_embeddings: bool = False
    embed_model: str = "nomic-embed-text"
    top_k: int = 5
    min_score: float = 0.02
    """Floor for TF-IDF scores, which is what runs while use_embeddings is off.

    Measured on a real index: a correct match scores 0.26-0.36 and unrelated
    text scores exactly 0.000, so TF-IDF separates cleanly and the floor only
    has to be above zero. A floor of 0.5 here rejects every correct answer —
    it is an embedding number, and the two scorers do not share a scale.
    """

    min_score_embeddings: float = 0.5
    """Floor for cosine similarity, used when use_embeddings is on.

    Needs to be far higher than the TF-IDF floor: measured with
    nomic-embed-text, a related pair scores 0.705 and an *unrelated* pair
    still scores 0.297, so anything under ~0.5 admits everything. Keeping
    one number for both modes is what made 0.02 silently wrong for
    embeddings and 0.5 silently wrong for TF-IDF.
    """
    indexed_paths: list[str] = field(default_factory=list)


@dataclass
class RoutingSettings:
    """Which provider answers which kind of task.

    For someone paying for more than one provider: Gemini for spoken replies
    because it is fast and free, Anthropic for a long agentic run because it
    is right. Each value is a provider order, tried left to right, and the
    first one with a usable key wins.

    Empty means "use the router's default order", so an installation that
    configures nothing behaves exactly as it did before this existed.

    `index` is deliberately absent and cannot be added: embedding sweeps the
    whole machine rather than sending a few chosen facts, so it never leaves
    it. See llm/router.py.
    """

    voice: list[str] = field(default_factory=list)
    chat: list[str] = field(default_factory=list)
    deep: list[str] = field(default_factory=list)
    classify: list[str] = field(default_factory=list)

    def as_preferences(self) -> dict:
        """The router's `preferences` mapping, skipping unset tasks.

        Unknown provider names raise rather than being dropped. A typo that
        silently falls through to the default order is the worst outcome
        here: the user believes they configured a route, the router ignores
        it, and nothing says so.
        """
        from jarvis.llm.router import PROVIDERS, Task

        out = {}
        for task in (Task.VOICE, Task.CHAT, Task.DEEP, Task.CLASSIFY):
            names = list(getattr(self, task.value, []) or [])
            if not names:
                continue
            for name in names:
                if name not in PROVIDERS:
                    raise ValueError(
                        f"routing.{task.value} names unknown provider "
                        f"{name!r}; known: {', '.join(PROVIDERS)}")
            out[task] = tuple(names)
        return out


@dataclass
class Settings:
    provider: str = "echo"
    model: str = ""
    api_key: str = ""
    base_url: str = ""
    temperature: float = 0.7
    max_tokens: int = 2048

    access_token: str = ""
    """Bearer token required of any client that is not on this machine.

    Empty until something needs it. See `web/app.py`: requests from loopback
    skip it, so the desktop stays frictionless and the phone does not."""

    onboarded: bool = False
    """False until the wizard completes. Drives first-launch routing."""

    canvas_url: str = ""
    """Your institution's Canvas host, e.g. https://canvas.school.edu.

    Canvas is per-institution — there is no single canvas.com to default
    to, so this cannot be guessed and the brief says so rather than
    silently omitting coursework."""

    canvas_token: str = ""
    """A Canvas API token, from Account -> Settings -> New Access Token.

    Read-only use: the brief asks for planner items and nothing else. This
    file is 0600 and gitignored; see `save`."""

    voice_name: str = ""

    wake_threshold: float = 0.0
    """Wake-word sensitivity, 0..1; 0 means use the built-in default.

    Voices differ, and the shipped 0.6 sits above openWakeWord's own default
    on the argument that a false accept costs more than a false reject. That
    holds only while a reject costs *one* repeat — at two or three the trade
    has inverted, and the person at the microphone is the only one who can
    tell which side they are on. `jarvis voice` prints the scores it saw so
    the number comes from measurement.
    """
    """Which voice speaks. A display name ("Martha", "Rishi"), a full
    AVSpeechSynthesisVoice identifier, or a language tag ("en-GB").

    Empty means "the best one installed", which is what you want: the
    system default is Samantha in compact quality, and picking it is the
    single biggest reason a Mac sounds like a Mac. See voice/voices.py —
    asking for a voice that is not installed silently returns the default
    rather than failing, so this is resolved and verified, not trusted."""

    voice_cloud: str = ""
    """"openai", "elevenlabs", or empty for the Mac's own voices.

    Off by default, and not because it is hard. Everything else here runs
    on this machine; this sends the assistant's replies — which are about
    your calendar, your files, your messages — to a third party. It also
    costs the latency budget tts.py is built around: local speech is
    ~40ms a sentence, a network round trip is several hundred, every
    sentence. Better voice, slower start. See voice/cloudtts.py."""

    voice_cloud_key: str = ""
    """API key for `voice_cloud`. Falls back to OPENAI_API_KEY or
    ELEVENLABS_API_KEY in the environment. This file is 0600."""

    voice_cloud_voice: str = ""
    """Vendor voice id. Empty picks the vendor's default."""

    autonomy: AutonomySettings = field(default_factory=AutonomySettings)
    rag: RagSettings = field(default_factory=RagSettings)
    routing: RoutingSettings = field(default_factory=RoutingSettings)

    path: Path = field(default=DEFAULT_SETTINGS_PATH, repr=False)

    # -- persistence -----------------------------------------------------

    @staticmethod
    def load(path: Path | None = None) -> "Settings":
        path = Path(path or DEFAULT_SETTINGS_PATH).expanduser()
        if not path.exists():
            return Settings(path=path)
        try:
            raw = json.loads(path.read_text())
        except (json.JSONDecodeError, OSError):
            # A corrupt settings file must not stop Jarvis from starting —
            # the user would have no UI left to fix it from.
            return Settings(path=path)
        autonomy = AutonomySettings(**{
            k: v for k, v in (raw.get("autonomy") or {}).items()
            if k in AutonomySettings.__dataclass_fields__})
        rag = RagSettings(**{
            k: v for k, v in (raw.get("rag") or {}).items()
            if k in RagSettings.__dataclass_fields__})
        routing = RoutingSettings(**{
            k: v for k, v in (raw.get("routing") or {}).items()
            if k in RoutingSettings.__dataclass_fields__})
        known = {k: v for k, v in raw.items()
                 if k in Settings.__dataclass_fields__
                 and k not in ("autonomy", "rag", "routing", "path")}
        return Settings(**known, autonomy=autonomy, rag=rag, routing=routing,
                        path=path)

    def save(self) -> None:
        """0600, enforced on every write. It holds API keys.

        The mode argument to `os.open` applies only when the file is
        *created*. A settings.json that arrived some other way — checked out
        by git, copied from a backup, restored by a sync tool — keeps the
        mode it arrived with, and this one arrived 0644. It held an access
        token that is bearer-equivalent and a field for a provider API key,
        world-readable, under a docstring claiming 0600.

        So the chmod is unconditional rather than left to creation.
        """
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {k: v for k, v in asdict(self).items() if k != "path"}
        blob = json.dumps(payload, indent=2, sort_keys=True, default=str)
        fd = os.open(self.path, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
        try:
            os.write(fd, blob.encode())
        finally:
            os.close(fd)
        os.chmod(self.path, 0o600)

    # -- views -----------------------------------------------------------

    def redacted(self) -> dict[str, Any]:
        """Safe for the UI, the event stream and the log."""
        payload = {k: v for k, v in asdict(self).items()
                   if k not in ("path", "api_key", "access_token")}
        payload["has_api_key"] = bool(self.api_key)
        payload["has_access_token"] = bool(self.access_token)
        return payload

    def ensure_access_token(self) -> str:
        """Mint one if there is none. Called before any non-local bind."""
        import secrets

        if not self.access_token:
            self.access_token = secrets.token_urlsafe(24)
            self.save()
        return self.access_token

    def provider_config(self):
        from jarvis.llm import ProviderConfig

        return ProviderConfig(
            name=self.provider, model=self.model, api_key=self.api_key,
            base_url=self.base_url, temperature=self.temperature,
            max_tokens=self.max_tokens,
            extra={"embed_model": self.rag.embed_model},
        )
