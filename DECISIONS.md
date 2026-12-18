# Decisions

Choices made without pausing to ask, per the V1 brief's autonomous-execution
rules. Each entry says what was ambiguous, what was picked, and why — so a
later reader can overturn one without re-deriving the whole argument.

## D1 — This builds on the existing Jarvis, it does not replace it

**Ambiguity.** The V1 brief reads as greenfield ("Build the core local
application first"), but this repository already contains five phases of
Jarvis: a permission layer with 473 tests covering a broker, tier dispatch,
path containment, self-protection, a kill switch, a trust boundary, durable
provenance and a memory tier. Brief item 1.3 — "modular tool system with full
computer access", permission-controlled, with an autonomy toggle — is
substantially what that layer already is.

**Decision.** Treat the brief as the plan for making the existing Jarvis
*usable*, and build on the layer rather than beside it.

**Why.** The asymmetry is one-sided. Building on what exists costs nothing and
is reversible; starting fresh discards the part that is genuinely hard to get
right and hard to retrofit. A permission layer added to a working assistant
afterwards is a permission layer with holes — that is the whole reason this
project did it first. If the intent really was a clean rebuild, the existing
code is untouched in git and this decision reverses cheaply.

## D2 — "Autonomous Mode" widens tiers; it does not disable approval

**Ambiguity.** The brief asks for "a simple toggle for Autonomous Mode vs. Ask
Before Executing". Read literally, that is a switch that turns the trust
boundary off.

**Decision.** Autonomous mode changes *which tiers run without a prompt*. It
is scoped (to a session and optionally a path prefix), time-boxed, audited on
every use, and it never applies to a turn that ingested untrusted content.
It cannot reach `never`-tier tools at all.

**Why.** The existing design has a deliberate, tested property: a turn with no
user present cannot approve its own confirm-tier work, and untrusted content
can never by itself trigger a confirm-tier action. A naive toggle removes
exactly that, and removes it globally and permanently, which is the failure
the layer exists to prevent. Widening tiers gets the user the ergonomics they
asked for — stop prompting me for every write — while keeping the property
that a hostile web page cannot spend the allowance. This is the same shape as
the standing grants that already exist, so it reuses their machinery rather
than adding a second, weaker policy path.

## D3 — Retrieval defaults to TF-IDF, embeddings are opt-in

**Ambiguity.** "Local RAG pipeline" does not say which retrieval method, and
the machine has no Ollama install and no embedding model.

**Decision.** Default to TF-IDF + cosine similarity (scikit-learn, already
present). Use Ollama embeddings when an Ollama server is reachable and the
user opts in.

**Why.** It is the simplest thing that works with zero setup, zero network and
zero model download, which is what "most reliable default" means here. A V1
that cannot retrieve until the user installs a 2GB model is not a working V1.
Embeddings are better at paraphrase matching and are worth having, so the
interface is written to accept either from the start.

## D4 — FastAPI + uvicorn for the HTTP/WebSocket layer

**Ambiguity.** The brief needs a local UI, an onboarding wizard, and later a
PWA that talks to this backend. Nothing specified a web stack, and the project
had deliberately few dependencies.

**Decision.** FastAPI and uvicorn.

**Why.** Phase 2 needs WebSockets for the phone client, and `http.server` from
the standard library makes that painful enough that it would get rewritten.
The project's zero-dependency property was already given up for `cryptography`
in Phase 5, with that tradeoff recorded, so the marginal cost here is lower
than it was. Noted as a cost rather than a free choice: the layer no longer
installs from the standard library alone.

## D5 — An Echo provider ships alongside the real ones

**Ambiguity.** The brief wants free LLMs working out of the box, but Ollama is
not installed on this machine and API providers need a key the assistant must
not enter on the user's behalf.

**Decision.** Ship a local `echo` provider that needs no key and no network,
and make it the default until the user configures a real one in the wizard.

**Why.** It makes the whole pipeline — tools, RAG, permissions, UI — runnable
and testable end to end today, which is the difference between a V1 that
starts and a V1 that starts only after someone downloads a model. The smoke
tests run against it, so they do not depend on a network or a key.
