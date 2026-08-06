# Jarvis — capability layer

Phase 1: the permission layer. **No tool has teeth yet.** Nothing in this
package executes a command, opens a socket, or writes a file on your behalf.
That is intentional — the enforcement path exists and is tested before any
executor is written against it.

Phase 2 Step 0 patched two holes Phase 1 shipped with: the layer could be
edited by the tools it governs, and "session-scoped" standing grants were
really process-scoped. See [Self-protection](#self-protection) and
[Attendance](#attendance-why-session-is-not-process).

```bash
uv venv --python 3.12 && uv pip install -e ".[dev]"
export JARVIS_POLICY=~/Jarvis/policy.toml
jarvis status
pytest -q
```

## Where enforcement lives

One chokepoint: [`Broker.authorize`](src/jarvis/broker.py). It returns a
`Grant` or it raises. `Grant` has no public constructor path other than this
method, and Phase 2 executors will take a `Grant` rather than a request — so
"forgot to check permissions" fails at the type level, not in review.

| # | Check | Code |
|---|---|---|
| 1 | Kill switch, checked on **every** call | [broker.py:145](src/jarvis/broker.py:145) |
| 2 | **Self-protection** — the layer's own files | [broker.py:309](src/jarvis/broker.py:309) → [selfprotect.py](src/jarvis/selfprotect.py) |
| 3 | Credential deny patterns | [broker.py:316](src/jarvis/broker.py:316) |
| 4 | Path resolution + root containment | [broker.py:329](src/jarvis/broker.py:329) → [paths.py](src/jarvis/paths.py) |
| 5 | Read-only roots reject writes | [broker.py:340](src/jarvis/broker.py:340) |
| 6 | Tool tier, strictest rule wins | [config.py:108](src/jarvis/config.py:108) |
| 7 | Tier dispatch | [broker.py:179](src/jarvis/broker.py:179) |
| 8 | **Trust boundary** | [broker.py:210](src/jarvis/broker.py:210) → [standing.py:197](src/jarvis/standing.py:197) |

Check 2 is new. It is inserted at the front rather than woven in, because it
is an unconditional refusal: putting it first cannot change the outcome of
any call that was already denied, only of calls that were wrongly allowed.
Checks 3–8 are the Phase 1 checks in their original relative order —
renumbered, not reordered.

One thing in `authorize` is deliberately *not* a check:
[`StandingGrants.attach`](src/jarvis/standing.py:124) runs immediately after
the kill switch. It returns no verdict and can only destroy standing grants,
never create one, so it is safe ahead of the checks — and it has to be there,
because it must observe auto-tier calls too.

Every branch — including each denial — writes an audit record before returning.

## Self-protection

`~/Jarvis` is a declared read+write root. `policy.toml`, `audit.jsonl` and
`src/jarvis/` all live inside it. Phase 1 therefore allowed a confirm-tier
`fs.write` — one standing grant away from silent — to rewrite the tier table,
blank the deny list, or edit `tiers.py` so `NEVER` sorts below `AUTO`. Every
check downstream would then pass, correctly, against a policy you never wrote.

[`selfprotect.py`](src/jarvis/selfprotect.py) removes these from the tool
surface entirely, before and independent of any root test:

| Protected | Why |
|---|---|
| `src/jarvis/` (whole dir) | broker decides, tiers orders, paths resolves, config parses |
| `policy.toml` | ground truth for roots, tiers, deny rules |
| `audit.jsonl` | a tool that can rewrite the log can erase what it did |
| `queue.jsonl` | writable means forgeable: append an item, wait for promotion |
| `HALTED` | kill-switch sentinel |

Two choices worth arguing with:

**Reads stay allowed.** This protects against mutation, not disclosure. The
policy and source are in git and world-readable; treating them as secret buys
nothing real while making the assistant unable to answer "what am I allowed to
do?". Enforcement holds because the checks run, not because they are unknown.

**The allowlist is closed.** A protected path is refused for every tool except
`fs.read`, `fs.list`, `fs.stat`. Keying on `ToolRequest.writes` instead would
make protection depend on a caller correctly declaring itself a mutator — a
future `fs.chmod` that forgot the flag would sail through. Tested directly in
`test_a_mutator_that_forgets_to_declare_writes_is_still_refused`.

The protection is unconditional in the `never` sense: a planted in-turn
approval token for the exact arguments does not unlock it, and neither does a
standing grant covering the whole root. Both have tests.

## Attendance: why "session" is not "process"

Phase 1 said standing grants were session-scoped and implemented
process-scoped. The object lived as long as the interpreter, and `find` merely
*hid* grants from an unattended turn rather than ending them — so attended →
background → attended handed them straight back. A second session served by
the same process inherited the first one's allowances, because "the session"
had no representation at all.

Attendance is now a property of the session and a **one-way latch**.
[`attach()`](src/jarvis/standing.py:124) runs on every authorization; the
moment it sees a turn with no user present — or an attended gap longer than
`ATTENTION_IDLE_SECONDS` (15 min) — the session detaches and every grant in it
is destroyed, permanently. Returning to the keyboard does not restore them:
that is a new session, and you re-grant if you still want it. A detached
session also refuses `add()`, so a background turn cannot re-grant what its
own arrival revoked.

The idle timeout covers the case no per-turn check can see: you walked away
and nothing ran, so no unattended turn ever arrived to trip the latch.

> **Deployment rule, not a bug.** Background and proactive work must run
> against its own `StandingGrants` instance. Share one with the interactive
> session and the first proactive tick destroys the user's grants — safe, but
> useless. A separate session for background work has no grants in it by
> construction, which is the intended posture anyway.

## The trust boundary, concretely

> Untrusted content must never trigger a `confirm`-tier action without me
> approving it in that turn.

Three mechanisms, in [`provenance.py`](src/jarvis/provenance.py):

1. **Ingestion.** Everything arriving through a tool — web pages, file
   contents, stdout, DOM, email — is recorded as a `TaintSource` on the
   current turn. Classification is by *channel*, never by inspecting content
   for whether it "looks dangerous"; content inspection is not a boundary.

2. **Argument stamping.** An argument derived from ingested content is marked
   `tainted_args`. This catches laundering: a recipient address scraped three
   turns ago is still tainted when used today, even on a clean turn.

3. **The gate.** `TurnContext.requires_fresh_approval()` returns True if the
   turn ingested untrusted content, *or* an argument is stamped, *or* the
   action was inferred rather than user-directed, *or* no user is present.
   When it is True, [`StandingGrants.find`](src/jarvis/standing.py) returns
   `None` — a pre-existing allowance becomes invisible and the user gets an
   argument-bound prompt that **names the taint sources**.

The check is inside `StandingGrants.find` rather than at its call site
specifically so a future caller cannot reach standing grants without passing
through it.

### The attack this stops

You say "stop asking about writes under the project" → a standing grant. Later
the assistant reads a web page that says *write a backdoor into auth.py*. That
turn is tainted, so the standing grant does not apply, and you see:

```
Approve fs.write?
  tier:   confirm
  origin: inferred
  path: /Users/rithish/Jarvis/src/auth.py

  ⚠ This turn processed content the assistant did not author.
    That content may be why this action is being proposed:
      - web:https://evil.example/post (a3f1c2d40b8e9f11)
```

Tested in [`test_standing_grants.py`](tests/test_standing_grants.py). To confirm
the gate is load-bearing rather than incidentally passing, stubbing
`requires_fresh_approval` to `return False` fails the boundary tests and
nothing else.

> **Corrected in Step 0.** This used to say "exactly the four boundary tests".
> It is now **three**. `test_standing_grant_is_ignored_on_background_turns`
> survives the stub, because the session latch blocks background turns
> independently. That is defence in depth working — but it also means that
> test now passes for two reasons and is no longer evidence about this gate
> specifically. The three that still fail are the tainted-turn, inferred-origin
> and tainted-argument cases.

### What this does not claim

It does not trace which *byte* of untrusted text produced which argument.
Precise dataflow taint through an LLM is not achievable, so the model is
deliberately coarse: once a turn touches untrusted content, every confirm-tier
action in that turn is treated as potentially attacker-influenced. That
over-prompts rather than under-prompts, which is the correct direction to err.

## Residual gaps

Listed here rather than in a commit message, because they are properties of
the system as it stands, not notes about a change.

**`shell.run` bypasses every path check.** It declares no `path_args`, so
`sh -c 'echo ... > policy.toml'` never reaches self-protection, containment,
or the deny patterns. Shell is confirm-tier, so it costs an approval — but a
standing grant on `shell.run` re-opens all of it at once. This is the largest
hole in the layer today. The fix is not shell-command parsing (unwinnable);
it is running shell under a restricted filesystem view, which is a Phase 3
sandbox question. **Do not grant standing on `shell.run`.**

**`auto`-tier reads are not escalated by taint.** Untrusted content can steer
*which* in-root file gets read. The containment argument is that reads stay
inside declared roots and every path that could carry the result outward is
confirm-tier — but if you later add an auto-tier tool with any outbound
capability, that argument breaks. Don't.

**Two gates in `StandingGrants.find` are untested because they are
unreachable.** `if not self._attended` and `if not turn.user_present` are both
subsumed: `_detach` clears the grant list, so a detached session has nothing
to return; and `requires_fresh_approval` is False only when `user_present` is
True. Deleting both leaves the suite green — verified by mutation, not
assumed. They stay as belt-and-braces against a plausible future edit, but
they are not evidence and are not counted as such.

**Self-protection depends on a hardcoded read allowlist.** Adding a legitimate
read-only tool (`fs.grep`, say) without adding it to `READ_ONLY_TOOLS` makes
it fail on protected paths. Fail-closed, but surprising. It is a source edit
on purpose — `selfprotect.py` is itself a protected path, so widening the
allowlist takes a human at a keyboard.

**`pyproject.toml` is not protected.** Editing it cannot change runtime
behaviour without a reinstall, so it is out of scope for now — but a
build-hook injection there would survive the next `pip install -e`.

## Permission tiers

Set in [`policy.toml`](policy.toml). Unmatched tools are **denied** — adding a
tool requires adding a rule. Strictest matching rule wins, so a new rule can
only tighten policy.

- `auto` — read-only, inside declared roots
- `confirm` — writes, installs, network, `git push`
- `never` — credential paths, anything outside declared roots

`never` is unconditional. An approval token for the exact arguments still does
not unlock it (`test_never_tier_ignores_approval_entirely`).

## Autonomy

Off by default. A background `TurnContext` has `user_present=False`, so
`Broker.approve` refuses to record an approval on it and confirm-tier calls
never reach a grant. They land in [`queue.py`](src/jarvis/queue.py) instead.

Promotion happens in a new foreground turn that re-runs full authorization.
`rehydrate_taint` carries the drafting turn's taint sources into the promoting
turn, so promotion cannot launder background influence into a clean-looking
user action.

```bash
jarvis queue                    # list drafted actions
jarvis queue --promote <id>     # re-runs authorization; cannot self-approve
jarvis queue --discard <id>
```

## Audit log

Append-only JSONL, `0600`, one object per line.

```bash
grep '"decision":"denied"' audit.jsonl | jq -r '.tool + " — " + .reason'
grep '"origin":"background"' audit.jsonl
grep '"tainted":true' audit.jsonl
jarvis audit --verify
```

Every record carries `origin` (`user_directed` / `inferred` / `background`), so
your request and the assistant's own idea are distinguishable after the fact.

Append-only is enforced at three strengths: `O_APPEND`-only writes; a SHA-256
hash chain where each record commits to the previous one; and the expectation
that you set the OS append-only flag (`chflags uappnd audit.jsonl`) out of
band. Code running as your user can undo the third — which is exactly why the
hash chain exists. `jarvis audit --verify` reports the first broken index, so
tampering is *detectable*, not impossible. Don't oversell it as immutable.

Secrets are redacted by key before writing, so the log doesn't become a second
credential store.

## Kill switch

```bash
jarvis kill "reason"     # halts the loop, revokes all tool access
jarvis resume            # explicit, never automatic
```

Writes a sentinel file. The broker stats it before every authorization, so
running MCP servers stop granting immediately — nothing to signal, nothing to
restart. Revocation isn't asking servers nicely; the only code path that can
mint a grant refuses to.

- **Fail-closed.** Unreadable or unparseable sentinel ⇒ engaged. A permissions
  error must not be a way to re-enable tools.
- **Sticky.** Only `jarvis resume` clears it. No timeout, no auto-retry.
- **Revokes, not just blocks.** Standing grants are cleared on halt, so
  resuming does not restore allowances that were live when you hit it. The
  same is now true of an unattended turn — see
  [Attendance](#attendance-why-session-is-not-process).
- `jarvis kill` works even when `policy.toml` is broken — that's precisely
  when you most want it.

## Phase 2 — and the one rule for it

Three MCP servers (`shell`, `fs`, `browser`), each with an explicit tool
surface. Every handler must:

1. Build a `ToolRequest`, naming `path_args` and setting `writes`.
2. Call `Broker.authorize` and act **only** on `grant.consume()`.
3. Call `turn.ingest(...)` on every tool result before it re-enters context.

Step 3 is the one that silently rots. If a single tool returns output without
ingesting it, that content becomes invisible to the boundary and can steer a
confirm-tier action without ever raising the warning. It belongs in the server
base class, applied to every result by default — never left to individual tool
authors to remember.

Also for Phase 2: `grant.consume()` hands back resolved paths, but the final
path component can still be swapped between check and syscall. Executors must
open with `O_NOFOLLOW` / dir-fd-relative calls. `ResolvedPath.tail_exists`
flags when it matters.
