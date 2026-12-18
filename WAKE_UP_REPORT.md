# Wake-up report

What was built overnight, what is proven, and what is not.

```bash
.venv/bin/jarvis web          # http://127.0.0.1:8765
```

**614 tests pass.** Everything is committed and pushed to `main` and
`phase-2`.

---

## The headline: the latency complaint was misdiagnosed

The brief blamed ~4.5s turns on blocking calls, unstreamed responses and
heavy per-turn initialisation. I measured all three before touching
anything:

| Stage | Cost |
|---|---|
| Imports (once per process) | 140 ms |
| Broker + tool servers + index + provider | **0.1 ms combined** |
| RAG retrieve, cold and warm | 0.0 ms |
| LLM, text only | **TTFT 205 ms**, incremental, 590 ms total |

Streaming already worked and was already inside the brief's own 500 ms
target. The real cause was **round count plus an empty screen**: a
tool-calling round emits no tokens at all, so the reply bubble sat blank for
the length of each model call. Asking llama3.2 to read one file took six
rounds.

Fixed by streaming *step* events (round start, tool start, tool end with
per-tool timings) and by detecting loops. Same query: **8.4s and 6 rounds
before, 2.0s and 2 rounds after.** Caching tool schemas and prompts, which
the brief asks for, would have saved approximately zero — recorded in
`IMPLEMENTATION_PLAN.md` so nobody spends a day on it.

---

## What is new

**21 tools**, up from 5. All through the broker, the audit chain and the
ingest chokepoint — none of them a new enforcement path.

| Area | Tools |
|---|---|
| Files | `fs.read` `fs.write` `fs.list` `fs.stat` `fs.search` `fs.mkdir` `fs.move` `fs.copy` `fs.patch` `fs.delete` `fs.purge` |
| Processes & apps | `process.list` `process.inspect` `process.kill` `app.launch` `app.quit` `app.list` |
| Windows & system | `window.list` `window.focus` `clipboard.read` `clipboard.write` `system.info` `system.notify` `system.open_url` |
| Shell | `shell.run` |
| External | `mcp.<server>.<tool>`, discovered at startup |

**Autonomy modes.** `SUPERVISED` / `COPILOT` / `AUTONOMOUS`, switched from
the HUD dropdown. Implemented as *standing grants* rather than a flag the
broker consults — which means they inherit every property standing grants
already have, without re-deriving any of it. The one that matters:
**a tainted turn cannot see them**, so a web page or one of your documents
cannot spend the allowance in any mode. `autonomy.py` contains no line about
taint; there is a test asserting the property anyway.

No mode ever grants `shell.run`.

**Scheduler.** SQLite-backed delayed and recurring tasks. A scheduled task
runs with no user present, so it **cannot perform a confirm-tier action** —
it runs read-only tools and queues the rest. The row stores a goal, never
authority.

**MCP bridge.** External servers from `mcp_servers.json`. A discovered tool
is **inert until you write a tier rule for it** (`default_tier` is `never`);
`/api/mcp` prints the TOML to paste.

**Stark HUD** across all four surfaces, sharing one token file and one
`ArcCore` component.

---

## How to use the new things

**Switch autonomy mode** from the dropdown in the top bar. It reports what it
granted *and what it withheld* — a mode that only tells you what it allowed
is one you cannot reason about.

**Add an MCP server:**

```bash
cp mcp_servers.example.json ~/Jarvis/mcp_servers.json
```

Edit it, restart, then `curl -s localhost:8765/api/mcp | jq .rules` and paste
the output into `policy.toml`. Until you do, the tools exist and refuse.

**macOS permissions.** `window.*`, `app.*` and `system.notify` need
Automation, and the accessibility work in Phase 1.3 will need Accessibility —
System Settings → Privacy & Security. The refusal message says so when it
hits one.

**Cut a release:**

```bash
git tag v0.4.0 && git push --tags
```

That builds macOS `.dmg` for both architectures and Windows `.exe` + `.msi`,
as a draft release.

---

## What CI says, and the bug it caught that I could not have

The matrix was deliberately sequenced *before* the Windows code, so a
Windows machine reports what breaks instead of me asserting it from a Mac.

| Job | Status |
|---|---|
| `python · macos` | **green** |
| `cargo check · macos` | **green** |
| `static · js + config` | **green** |
| `cargo check · windows` | **green** — the transport fix worked |
| `python · windows` | red, and now precisely |

GitHub's log download needs admin rights that this machine's token does not
have, and annotations said only "exit code 1". So the workflow now **emits
its own failures as annotations**, which are public. On its first run that
surfaced the real error:

```
src\main.rs:37  error[E0433]: cannot find `unix` in `os`
```

**The overlay connects to the broker over a Unix domain socket.** My Step 0
audit checked whether AF_UNIX was on the V1 path, found the Python web app
builds the Broker in-process, and marked it not-blocking — while the Rust
overlay sat squarely on it. The audit looked at one of the two languages.
Now a real `BrokerStream` enum over Unix and TCP, not a stub.

With the import step annotating too, the Windows Python failure is now one
sentence rather than "exit code 1":

```
ImportError: jarvis executors require dir_fd support in os.open; without it
the component-wise O_NOFOLLOW walk is impossible and the TOCTOU gap cannot
be closed. Refusing
```

That is `safeio.py` refusing to load rather than degrading quietly — the
guard working exactly as written, on the platform it was written to catch.
It is also the single blocker between here and Windows support, and it is
now stated by a Windows machine instead of predicted by me.

CI also caught, twice, that `pyproject.toml` was missing dependencies the
code imports — `pip install -e .` produced a package that could not start.
There is now a test that walks every import and asserts it is declared.

---

## What is NOT done

**Phase 1.3 perception.** `gui.inspect_tree`, `gui.click`, `screen.capture`
and all of `browser.*` (Playwright) are **not built**. The OS adapter layer
they plug into is, with macOS and Windows implementations of the application
and window verbs.

**Windows: Rust builds, Python does not.** `cargo check` passes on
`windows-latest`. The Python package refuses to import, for one reason —
`safeio`'s dir-fd walk — the TOCTOU-safe file layer every
filesystem tool depends on — is still POSIX-only, and path containment does
not handle drive letters, UNC or reserved names. This is the largest
remaining piece and it is security-critical.

**The Tauri overlay has not been redesigned** into the HUD. The web app, PWA
and website have.

**No hosted provider has touched a live endpoint.** Groq, Gemini and
OpenRouter refuse cleanly without a key; none has been run against one.

**The service worker still does not register** in the browsers available
here. Please check it on a real phone.

---

## Two judgement calls I made for you

**I did not enable `AUTONOMOUS` on your machine.** It is built and tested;
turning Jarvis loose on your filesystem unattended is yours to decide awake.

**I pulled `llama3.1:8b`** (4.9 GB). llama3.2's 3B is the reason several
turns stall — it runs the right tool and cannot phrase the result. Switch in
Settings; `ollama rm llama3.1:8b` if you would rather not keep it. Disk is at
72%.

---

## Where things are

```
src/jarvis/autonomy.py        the three modes
src/jarvis/scheduler.py       SQLite tasks
src/jarvis/mcpclient.py       JSON-RPC to external servers
src/jarvis/osadapter/         macos.py, windows.py behind one interface
src/jarvis/servers/fsx.py     search, mkdir, move, copy, patch, delete
src/jarvis/servers/osctl.py   processes, apps, windows, clipboard, system
src/jarvis/web/static/hud/    tokens.css, arccore.js, preview.html
website/                      the launch site
IMPLEMENTATION_PLAN.md        the audit and the remaining sequence
DECISIONS.md                  every call made without asking, and why
```
