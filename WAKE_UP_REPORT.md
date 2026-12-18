# Wake-up report

What was built while you were away, what runs, and what does not.

## The short version

The brief read as greenfield, but this repository already held five phases of
Jarvis: a permission layer with 473 tests and no assistant behind it. I built
the assistant on top rather than beside it — see [DECISIONS.md](DECISIONS.md)
D1 — because losing that layer was the one irreversible option on the table.

**Phase 1 is done and runs end to end. Phases 2 and 3 are built and tested,
with one item in Phase 2 I could not verify on this machine.**

```bash
.venv/bin/jarvis web          # http://127.0.0.1:8765
```

517 tests pass, including 45 new ones that need no API key, no model download
and no network.

## What works

| | |
|---|---|
| **Five LLM providers** | `ollama` (local), `groq`, `gemini`, `openrouter`, and `echo`, which needs nothing and is the default |
| **Personal knowledge** | txt / Markdown / PDF / source, chunked and indexed locally. TF-IDF by default, Ollama embeddings opt-in. Answers cite `file#chunk` |
| **Tool use** | `fs.read`, `fs.write`, `fs.list`, `fs.stat`, `shell.run` — every call through the broker, every result through the taint chokepoint |
| **Onboarding wizard** | Three steps on first launch: model, documents, permissions |
| **Autonomy toggle** | Widens tiers rather than disabling approval. Scoped, time-boxed, revocable |
| **Web UI** | Chat with streamed replies, approval dialogs, settings, kill switch |
| **PWA** | Manifest, service worker, iOS install tags. Verified rendering and full flow at 375×812 |
| **Landing site** | `website/` — static, no build step, no CDN |

Verified by actually running it, not only by tests: the wizard, provider
selection, document indexing, a streamed reply, the approval round-trip, the
kill switch, and the whole mobile flow in a 375×812 viewport.

## What I could not verify

**Service worker registration.** The configuration is correct — served from
`/sw.js` so it can claim root scope, right MIME type, secure context, and the
script is fetchable from the page. But registration failed in the embedded
browser I have, and headless Chrome did not resolve the promise either. The
scope bug I found and fixed was real (`/static/sw.js` can never control `/`),
so this is better than it was; I just cannot claim it installs offline until
someone loads it in a normal browser. **Please check this on your phone.**

**Every hosted provider.** Groq, Gemini and OpenRouter are written against
their documented APIs and refuse cleanly without a key, but none has been
run against a live endpoint — I have no key and will not use yours. Ollama
is not installed here either, so its path is unexercised beyond the
reachability check.

## Two bugs that only running it would find

**Autonomous mode granted standing on `shell.run`.** The README has said since
Phase 2 that you must never do this: shell declares no path arguments, so it
reaches the filesystem without containment or deny-pattern checks. My first
implementation enumerated every confirm-tier tool and granted them all — one
click in the wizard would have done it. Now an explicit denylist, with a test.

**Chat kept answering while the kill switch was engaged.** The broker refused
every tool, so nothing could change, but someone who presses "Stop everything"
and watches Jarvis keep talking will reasonably conclude the button is broken.
Chat now refuses too.

Two more in the index would have corrupted retrieval silently: re-indexing a
file left its stale chunks in place, and removing a source misaligned every
surviving chunk with another chunk's vector.

## What will surprise you

**A turn that reads your documents always asks before changing anything**,
even with autonomy on. Retrieved text is ingested as untrusted, and untrusted
content can never by itself trigger an action. This is the trust boundary
working, not failing — "summarise this PDF and act on it" is the canonical
injection path, and Jarvis cannot tell a file you wrote from one you were
sent. It is also the sharpest tension in the design: the fix is per-path trust
marking so your own notes can be declared authored-by-you, and it is not built.

**The pairing token is weaker than what the repo already contains.** Phase 5
built Ed25519 device enrollment with attended approval and revocation. The
phone client does not use it — it uses a shared bearer token, because wiring
the real thing is Phase 5 Step 1's job and I did not want to half-do it. A
token proves whoever holds the link, not which device, and cannot be revoked
per device.

## TODO, in the order I would do them

1. **Wire `identity.py` into the web transport.** Replace the pairing token
   with per-device keypairs. Everything needed is written and tested.
2. **Verify the PWA installs** on a real phone.
3. **Per-path trust marking** for the knowledge index, so your own notes stop
   forcing a prompt on every action.
4. **Sandbox `shell.run`.** Still the largest hole, now reachable by a model
   rather than only by you.
5. **Markdown rendering in chat.** Replies are plain text, deliberately —
   rendering model output as markup needs care, and `textContent` was the safe
   V1 answer.
6. **Conversation persistence.** History lives in memory and dies with the
   process. The memory tier from Phase 4 is the natural home.
7. **Package an installer** for the landing page to link to.

## Where things are

```
src/jarvis/llm/        providers
src/jarvis/rag/        documents + index
src/jarvis/agent.py    the loop
src/jarvis/settings.py preferences and keys (0600)
src/jarvis/web/        FastAPI app + PWA
website/               landing page
tests/test_v1_app.py   45 smoke tests
DECISIONS.md           every call I made without asking, and why
```

Settings live at `~/Jarvis/settings.json`, mode 0600, and hold your API key —
it is never returned by the API, never logged, and never in an error message.
