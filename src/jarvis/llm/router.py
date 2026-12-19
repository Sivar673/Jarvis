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

    def route(self, task: Task) -> Route:
        if task in self.overrides:
            return self.overrides[task]

        if task is Task.INDEX:
            # No cloud branch, deliberately. See the module docstring.
            return Route(self.fallback_provider, self.local_embed_model,
                         why="indexing stays on this machine")

        if "anthropic" in self.available:
            model, effort, why = _ANTHROPIC[task]
            return Route("anthropic", model, effort, why)

        for name in ("groq", "openrouter"):
            if name in self.available:
                return Route(name, _OPENAI_SHAPED[task],
                             why=f"no Anthropic key — {name} instead")

        if "gemini" in self.available:
            return Route("gemini", "gemini-2.0-flash",
                         why="no Anthropic key — Gemini instead")

        return Route(self.fallback_provider, self.fallback_model,
                     why="no hosted key — running locally")

    def explain(self) -> str:
        """Every route at once, for `jarvis status` and for arguing with."""
        return "\n".join(f"  {task.value:9} {self.route(task).describe()}"
                         for task in Task)
