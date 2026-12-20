"""Which model answers which kind of question.

Rithish's ask: once a key is in, "a small framework picks the best model per
task" — Haiku for quick voice replies, Opus for long tasks, a local model
plus embeddings for indexing.

Small is the operative word. This is a lookup table and a fallback chain, not
a scheduler and not a learned policy. A router that is hard to predict is
worse than no router, because the first question anyone asks when an answer
disappoints is "which model wrote that?" and the answer must be derivable
from the task alone.

## The tasks, and why these and not more

`VOICE` is latency-bound: the user is standing there waiting for sound, and
a reply that is twice as good and four seconds later is worse. `DEEP` is the
opposite — a long agentic run where the cost of a wrong turn dwarfs the
token bill. `CHAT` is the ordinary case. `CLASSIFY` is mechanical judgement
with a short answer. `INDEX` is embeddings.

Five is already more than the distinction earns; the temptation to add a
sixth for every new feature should be resisted until two tasks genuinely
want different models.

## Indexing never leaves the machine

`INDEX` always resolves to the local provider, whatever keys are present and
whatever the settings say. It is the one route with no cloud fallback.

This is not the same privacy line as the profile. Rithish decided his
profile and context may go to a hosted model — "it can have my information
for now" — and `sensitivity.py` is the guardrail on that. Indexing is
different in kind: it is not a few facts chosen for a prompt but a sweep of
the machine, and shipping every indexed document to a provider to be
embedded would send far more than any single turn ever asks for. Keeping it
local costs nothing — embeddings are the one job a small local model is
genuinely good at.

## Degrading is explicit, never silent

With no Anthropic key the router falls back, and `explain()` says what it
chose and why. A fallback nobody can see is how you end up debugging a
quality complaint for an hour before noticing every request went to an 8B
model.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum

__all__ = ["Task", "Route", "Router"]


class Task(str, Enum):
    VOICE = "voice"
    CHAT = "chat"
    DEEP = "deep"
    CLASSIFY = "classify"
    INDEX = "index"


@dataclass(frozen=True)
class Route:
    """One decision, with the reasoning attached rather than lost."""

    provider: str
    model: str
    effort: str | None = None
    why: str = ""

    def describe(self) -> str:
        bits = f"{self.provider}:{self.model}"
        if self.effort:
            bits += f" (effort {self.effort})"
        return f"{bits} — {self.why}" if self.why else bits


# Anthropic's current generation. Named explicitly rather than aliased to
# "latest": a model that changes under a running assistant changes its
# behaviour, its cost and its failure modes without anyone deciding to.
HAIKU = "claude-haiku-5-5"
SONNET = "claude-sonnet-5-5"
OPUS = "claude-opus-5-5"

_ANTHROPIC: dict[Task, tuple[str, str | None, str]] = {
    Task.VOICE: (HAIKU, "low", "spoken reply — latency over depth"),
    Task.CHAT: (OPUS, "medium", "ordinary turn"),
    Task.DEEP: (OPUS, "high", "long or agentic task — correctness over cost"),
    Task.CLASSIFY: (HAIKU, "low", "short mechanical judgement"),
}

_OPENAI_SHAPED: dict[Task, str] = {
    Task.VOICE: "llama-3.1-8b-instant",
    Task.CHAT: "llama-3.3-70b-versatile",
    Task.DEEP: "llama-3.3-70b-versatile",
    Task.CLASSIFY: "llama-3.1-8b-instant",
}

# Only the one model id this repo has actually exercised. A per-task split
# here is a one-line change once someone verifies the current pro-tier id
# against Google AI Studio — inventing one would route real traffic at a
# model string nobody has checked.
_GEMINI: dict[Task, str] = {
    Task.VOICE: "gemini-2.0-flash",
    Task.CHAT: "gemini-2.0-flash",
    Task.DEEP: "gemini-2.0-flash",
    Task.CLASSIFY: "gemini-2.0-flash",
}

PROVIDERS = ("anthropic", "gemini", "groq", "openrouter", "ollama")
"""Every provider a preference list may name. Used to reject typos at load
rather than silently skipping an entry that never matches."""

DEFAULT_PREFERENCE: tuple[str, ...] = ("anthropic", "groq", "openrouter",
                                       "gemini", "ollama")
"""The order this router used before preferences were configurable.

Kept as the default for every task so that introducing configuration cannot
change the behaviour of an installation that does not configure anything.
"""


@dataclass
class Router:
    """Resolves a task to a provider and model.

    `available` is the set of provider names that have a usable key right
    now, which the caller determines by asking each provider — the router
    does not reach for the network or the filesystem to find out. That keeps
    it a pure function of its inputs and therefore testable without mocking
    anything.
    """

    available: frozenset[str] = frozenset()
    fallback_provider: str = "ollama"
    fallback_model: str = "llama3.1:8b"
    local_embed_model: str = "nomic-embed-text"
    overrides: dict[Task, Route] = field(default_factory=dict)
    preferences: dict[Task, tuple[str, ...]] = field(default_factory=dict)
    """Provider order per task. Missing tasks use DEFAULT_PREFERENCE.

    This is what lets someone who pays for several providers decide which
    one answers what — Gemini for spoken replies because it is fast and
    free, Anthropic for a long agentic run because it is right — instead of
    the best available provider taking every task.
    """

    def route(self, task: Task) -> Route:
        if task in self.overrides:
            return self.overrides[task]

        if task is Task.INDEX:
            # No cloud branch, deliberately, and not configurable either:
            # a preference list cannot move indexing off this machine.
            # See the module docstring.
            return Route(self.fallback_provider, self.local_embed_model,
                         why="indexing stays on this machine")

        order = self.preferences.get(task) or DEFAULT_PREFERENCE
        skipped: list[str] = []
        for name in order:
            # The local provider needs no key, so it is always reachable.
            if name != self.fallback_provider and name not in self.available:
                skipped.append(name)
                continue
            return self._to(name, task, skipped)

        # Every named provider lacked a key and the list did not include the
        # local one. Degrade rather than fail, and say so.
        return Route(self.fallback_provider, self.fallback_model,
                     why=f"no key for {', '.join(order)} — running locally")

    def _to(self, provider: str, task: Task, skipped: list[str]) -> Route:
        """One provider's answer for one task, with the skipping explained.

        The `why` names what was passed over, because a downgrade nobody can
        see is how you spend an hour on a quality complaint before noticing
        every request went to an 8B model.
        """
        if provider == "anthropic":
            model, effort, why = _ANTHROPIC[task]
        elif provider in ("groq", "openrouter"):
            model, effort, why = _OPENAI_SHAPED[task], None, "preferred"
        elif provider == "gemini":
            model, effort, why = _GEMINI[task], None, "preferred"
        else:
            model, effort, why = self.fallback_model, None, "running locally"

        if skipped:
            why = f"no key for {', '.join(skipped)} — {provider} instead"
        return Route(provider, model, effort, why)

    def explain(self) -> str:
        """Every route at once, for `jarvis status` and for arguing with."""
        return "\n".join(f"  {task.value:9} {self.route(task).describe()}"
                         for task in Task)
