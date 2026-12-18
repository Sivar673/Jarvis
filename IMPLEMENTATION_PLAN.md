# Implementation plan — full-autonomy upgrade

Output of Step 0. Baseline: **518 tests green**, commit `58975d0`, macOS
arm64, Tauri v2, no CI.

---

## 1. Audit findings

### 1.1 The latency diagnosis is not what the brief assumes

The brief attributes ~4.5s turns to "blocking calls, unstreamed LLM
responses, heavy initialization per turn". Measured, none of those are true:

| Stage | Cost |
|---|---|
| Python imports (once per process) | 140 ms |
| Broker construct | 0.1 ms |
| Tool servers build | 0.1 ms |
| Knowledge index load | 0.1 ms |
| Provider build | 0.0 ms |
| RAG retrieve (cold / warm) | 0.0 / 0.0 ms |
| Tool schema + catalogue | 0.0 ms |
| **LLM, text only** | **TTFT 205 ms**, 24 chunks, 590 ms total |

Streaming already works and is genuinely incremental (first chunk 205 ms,
last 574 ms), already inside the brief's `TTFT < 500ms` target.

**The real cause is round count, and a UI gap.** A tool-calling round emits
*zero text* — the model returns only a tool call — so nothing streams and the
user watches a spinner for the full model call. Multiply by 2–6 rounds and
you get the 4.5s. Confirmed: asking llama3.2 to read a file produced 6 rounds
(`fs.read` ok, then `fs.list` five times) before the step bound stopped it.

So the fix is **not** async plumbing. It is:
1. Stream *tool-call events* to the UI, not just text, so each round shows
   what is happening instead of a spinner. (Phase 1.2)
2. Cut round count — better stop conditions, and a bigger default model.
3. Run independent read-only calls concurrently. (Phase 1.2)

Caching schemas and prompts, which the brief asks for, would save ~0 ms.
Recorded here so nobody spends a day on it.

### 1.2 Windows blockers, by severity

| Severity | What | Where |
|---|---|---|
| **Hard** | `O_NOFOLLOW` / `O_DIRECTORY` / `O_CLOEXEC` dir-fd walk — 12 uses. The entire TOCTOU-safe file layer. Windows has no dir-fd model; the equivalent is `CreateFileW` + `FILE_FLAG_OPEN_REPARSE_POINT` + `FILE_FLAG_BACKUP_SEMANTICS` through `ctypes` | `servers/safeio.py` |
| **Hard** | Path containment: drive letters, `\` vs `/`, case-insensitive compare, reserved names (`CON`, `NUL`, `AUX`), UNC `\\server\share`, `\\?\` prefixes, NTFS junctions | `paths.py`, `config.py`, `selfprotect.py` |
| Medium | `os.getuid()` — absent on Windows | `killswitch.py:87`, `device.py:94`, `service/server.py:354` |
| Medium | Shell: `PATH` default `/usr/bin:/bin:...`, no `pwsh`/`powershell` adapter, no `CTRL_BREAK_EVENT` process-tree kill | `servers/shell.py` |
| Low | `Path.home()/"Jarvis"` for state — should be `platformdirs` | `config.py`, `settings.py` |
| **Not blocking** | `AF_UNIX` service. **The V1 web path does not use it** — `web/app.py` builds the `Broker` in-process. The socket is the voice/overlay path only | `service/*` |
| Low | TTS uses `AVFoundation`, already `sys_platform == 'darwin'` gated | `voice/tts.py` |

Tauri: `bundle.targets` is `["app"]` (macOS only), no `.ico`, no
`capabilities/` directory, `main.rs` has a `#[cfg(not(target_os = "macos"))]`
fallback so it should compile on Windows but has no WebView2 transparency or
tray handling.

CI: none at all.

### 1.3 What cannot be verified on this machine

This is macOS arm64. **Windows path containment, the `CreateFileW` rewrite of
`safeio`, UI Automation, and the NSIS/MSI bundles cannot be run or tested
here.** For a security boundary, writing untested replacements for the
TOCTOU-safe file layer and declaring it done is precisely the failure mode
this project has spent five phases avoiding — the README already records two
cases where a check "passed" while the behaviour was broken.

Windows work therefore lands with CI proving it, not with my assertion. That
is what `.github/workflows/ci.yml` on `windows-latest` is for, and it is
sequenced *before* the Windows implementation rather than after.

None of `playwright`, `psutil`, `mss`, `Pillow`, `uiautomation`,
`send2trash`, `platformdirs` are installed yet.

---

## 2. File map

### Phase 1 — autonomy engine and toolset

**New**
```
src/jarvis/osadapter/__init__.py      platform detection, adapter registry
src/jarvis/osadapter/base.py          typed protocols every adapter implements
src/jarvis/osadapter/macos.py         AXUIElement, AppleScript, CoreGraphics
src/jarvis/osadapter/windows.py       UIAutomation, win32, WebView2
src/jarvis/servers/fsx.py             fs.search/mkdir/move/copy/patch/delete
src/jarvis/servers/proc.py            process.list/inspect/kill, app.launch/quit
src/jarvis/servers/gui.py             gui.inspect_tree/click/type/hotkey/drag/scroll
src/jarvis/servers/screen.py          screen.capture, window.*
src/jarvis/servers/web.py             browser.* over Playwright
src/jarvis/servers/sys.py             clipboard.*, system.*
src/jarvis/scheduler.py               SQLite-backed scheduler.create/list/cancel
src/jarvis/mcpclient.py               mcp_servers.json loader, mcp.* bridge
src/jarvis/autonomy.py                SUPERVISED | COPILOT | AUTONOMOUS
tests/test_osadapter.py  test_newtools.py  test_autonomy_modes.py
tests/test_scheduler.py  test_mcp_bridge.py
```

**Modified** — `agent.py` (Plan→Act→Observe→Verify→Recover, observation
compression, concurrent read-only calls, tool-event streaming), `policy.toml`
(tiers for ~30 new tools), `web/app.py` (event stream carries tool steps),
`broker.py` (risk classification hook).

Every new tool registers through `ToolServer`, so it inherits the broker, the
audit chain and the ingest chokepoint without any new enforcement path.

### Phase 2 — Windows
**New**: `src/jarvis/winpath.py`, `src/jarvis/servers/safeio_win.py`,
`tests/test_windows_paths.py`, `.github/workflows/ci.yml`,
`.github/workflows/release.yml`, `overlay/src-tauri/capabilities/*.json`,
`overlay/src-tauri/icons/icon.ico`.
**Modified**: `paths.py`, `safeio.py` (dispatch to platform impl),
`killswitch.py`, `device.py`, `shell.py`, `config.py`, `settings.py`,
`tauri.conf.json`, `main.rs`.

### Phases 3–5 — UI
**New**: `src/jarvis/web/static/hud/` (tokens.css, arccore.js, panels.js),
overlay rewrite, `website/` rebuild.
Shared `<ArcCore>` built once as a dependency-free SVG module and used by all
three surfaces, since the brief requires identical states everywhere.

---

## 3. Sequencing

Ordered so each step is verifiable when it lands, and so the security-
critical work is gated by CI rather than by assertion.

1. **Round-count and tool-event streaming** — fixes the actual latency
   complaint, testable here, no new dependencies.
2. **Autonomy modes** — `SUPERVISED` / `COPILOT` / `AUTONOMOUS` on the
   existing standing-grant machinery, which already gives the hard invariants
   the brief demands (taint guard, kill switch, full audit) for free.
3. **CI matrix on `windows-latest`** — before any Windows code, so the port
   is proven by a machine instead of by me.
4. **Windows path containment + `safeio`** — the hard, security-critical
   half, now with a Windows runner to prove it.
5. **Tool expansion**, cheapest-first: `fs.*` (no new deps) → `process`/`app`
   (`psutil`) → `clipboard`/`system` → `screen` (`mss`) → `gui` (per-platform
   accessibility) → `browser` (Playwright) → `scheduler` → `mcp`.
6. **Stark HUD design system**, then overlay, desktop, mobile, website.
7. **Tauri Windows bundles** and the release matrix.

## 4. Scope note

This is a multi-week programme, not a single session: ~30 new tools across
two platform adapters, a Playwright integration, an MCP client, a scheduler,
three UI rewrites and a release pipeline. I will work through it in the order
above and report what is done, what is proven, and what is written but
unverified — rather than reporting the whole brief as complete.
