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
    CONTROL = "control"
    """Driving the GUI: inspect the screen, then click or type.

    Its own route because it is the one task where the fast model is not
    merely worse but unusable. Measured on `gemini-3.1-flash-lite`: asked to
    click a named desktop icon, it called `gui.inspect_tree` without the
    `app` argument every time (0 clicks proposed in 4 runs), read back the
    frontmost window, and correctly reported it could not see the target.
    `gemini-helium` proposes a click about a third of the time (2 of 7).
    Neither is good; one is at least possible."""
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
    Task.CONTROL: (OPUS, "high", "driving the GUI — the weak model cannot"),
}

_OPENAI_SHAPED: dict[Task, str] = {
    Task.VOICE: "llama-3.1-8b-instant",
    Task.CHAT: "llama-3.3-70b-versatile",
    Task.DEEP: "llama-3.3-70b-versatile",
    Task.CLASSIFY: "llama-3.1-8b-instant",
    Task.CONTROL: "llama-3.3-70b-versatile",
}

# Measured against the account, not guessed, and not chosen by version
# number. One "Say: pong" each, December 2026:
#
#     gemini-3.8-flash        43936 ms   answered
#     gemini-3.7-flash         1837 ms   HTTP 503, high demand
#     gemini-3.6-flash        16474 ms   answered
#     gemini-3.5-flash        25043 ms   answered
#     gemini-2.5-flash          155 ms   HTTP 404, retired
#     gemini-3.1-flash-lite     538 ms   answered
#     gemini-3.5-flash-lite    2199 ms   answered
#
# The newest id is the slowest by eighty times: it is the one everybody is
# calling. gemini-2.0-flash, which this table held before anything actually
# routed to Gemini, is retired and 404s.
#
# These are a snapshot of someone else's load and will drift, which is why
# FailoverProvider exists — the chain, not the pin, is what keeps a turn
# answerable. Re-measure rather than bumping a version number.
#
# Pinned, never aliased: `gemini-flash-latest` and `gemini-pro-latest` both
# exist and both would change the model under a running assistant with
# nobody deciding to. Non-preview only: a `-preview` id can be withdrawn.
# The pro-class ids this account cannot actually use, checked rather than
# assumed: gemini-4-carbon, gemini-4-neon and gemini-3.1-pro-preview all
# return HTTP 429 "exceeded your current quota" on the free tier,
# gemini-4-argon is retired (404, redirects to carbon), gemini-4-hydrogen
# is 503. A table naming any of them would route every turn into an error.
#
# On two reasoning probes the cheapest usable model matched the others
# exactly — bat-and-ball 0.05 and Monday+72h Thursday, both correct — at
# 454ms against 3049ms for gemini-helium, which also spiked to 40s on the
# second. Two probes are not a quality benchmark, so DEEP keeps the
# stronger model: it is the route that is explicitly not latency-bound.
GEMINI_FAST = "gemini-3.1-flash-lite"
GEMINI_CHAT = "gemini-3.1-flash-lite"
GEMINI_DEEP = "gemini-helium"

_GEMINI: dict[Task, str] = {
    # Latency-bound: the user is waiting for sound.
    Task.VOICE: GEMINI_FAST,
    Task.CLASSIFY: GEMINI_FAST,
    Task.CHAT: GEMINI_CHAT,
    # Not latency-bound, so they can afford the slower, stronger one.
    Task.DEEP: GEMINI_DEEP,
    Task.CONTROL: GEMINI_DEEP,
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

    def chain(self, task: Task) -> list[Route]:
        """Every route for a task, best first, for runtime failover.

        `route` answers "who should take this", which is only half the
        question: a provider with a valid key still returns 503 when the
        model is busy, and a preference list that stops at the first live
        key leaves the turn to fail instead of trying the next name on it.
        Measured on gemini-3.8-flash, which returned "This model is
        currently experiencing high demand" with a perfectly good key.

        The local provider always terminates the chain, so there is always
        something left to try.
        """
        if task in self.overrides:
            return [self.overrides[task]]
        if task is Task.INDEX:
            return [self.route(task)]

        routes: list[Route] = []
        skipped: list[str] = []
        for name in (self.preferences.get(task) or DEFAULT_PREFERENCE):
            if name != self.fallback_provider and name not in self.available:
                skipped.append(name)
                continue
            routes.append(self._to(name, task, list(skipped)))
        if not any(r.provider == self.fallback_provider for r in routes):
            routes.append(Route(self.fallback_provider, self.fallback_model,
                                why="last resort — running locally"))
        return routes

    def explain(self) -> str:
        """Every route at once, for `jarvis status` and for arguing with."""
        return "\n".join(f"  {task.value:9} {self.route(task).describe()}"
                         for task in Task)
