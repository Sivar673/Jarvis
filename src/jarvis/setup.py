"""First run: what is ready, what is not, and what to do about it.

Jarvis asks a lot of a new machine — a model, a microphone, a calendar, a
network path to a phone — and every one of those is a separate permission
dialog or install step, granted in a different place, failing in a
different way. A list of instructions in a README does not survive that,
because the thing a user needs to know is not "here are nine steps" but
"which of the nine is the one that is currently broken".

So this probes rather than instructs. Every check actually tries the thing
and reports what it found, and every failure carries the one command or the
one Settings pane that fixes it.

## Probes do not hang

Several of these can block forever rather than fail: a microphone open with
no permission never returns, and an EventKit read behind an unanswered
dialog waits for a human. Each probe is bounded, and a probe that runs out
of time reports that it ran out of time — which is itself the answer, since
"waiting for you to click something" is the most common first-run state.
"""

from __future__ import annotations

import shutil
import subprocess
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

READY = "ready"
MISSING = "missing"
OPTIONAL = "optional"


@dataclass
class Check:
    name: str
    status: str
    detail: str = ""
    fix: str = ""

    @property
    def ok(self) -> bool:
        return self.status == READY


def _run(command: list[str], timeout: float = 6.0) -> tuple[int, str]:
    try:
        done = subprocess.run(command, capture_output=True, text=True,
                              timeout=timeout, shell=False)
    except (OSError, subprocess.SubprocessError):
        return 127, ""
    return done.returncode, (done.stdout or "") + (done.stderr or "")


# -- the model -------------------------------------------------------------

def check_model(settings) -> Check:
    provider = getattr(settings, "provider", "") or "none"
    model = getattr(settings, "model", "") or ""

    if provider in ("", "none", "echo"):
        return Check("Model", MISSING,
                     "no provider chosen",
                     "Open http://127.0.0.1:8765 and finish the setup wizard, "
                     "or set ANTHROPIC_API_KEY for Claude.")

    if provider == "ollama":
        code, out = _run(["ollama", "list"])
        if code == 127:
            return Check("Model", MISSING, "Ollama is not installed",
                         "brew install ollama && ollama serve")
        if code != 0:
            return Check("Model", MISSING, "Ollama is not running",
                         "ollama serve")
        installed = [line.split()[0] for line in out.splitlines()[1:] if line.strip()]
        if model and model not in installed:
            return Check("Model", MISSING,
                         f"{model} is not pulled (have: {', '.join(installed) or 'nothing'})",
                         f"ollama pull {model}")
        return Check("Model", READY, f"{provider}:{model}")

    key = getattr(settings, "api_key", "")
    import os
    env = os.environ.get(f"{provider.upper()}_API_KEY", "")
    if not key and not env:
        return Check("Model", MISSING, f"{provider} has no API key",
                     f"export {provider.upper()}_API_KEY=... "
                     f"or paste it into the setup wizard")
    return Check("Model", READY, f"{provider}:{model}")


def check_embeddings(settings) -> Check:
    """Only matters for search quality, so it is optional, not missing."""
    wanted = getattr(getattr(settings, "rag", None), "embed_model",
                     "nomic-embed-text")
    code, out = _run(["ollama", "list"])
    if code != 0:
        return Check("Embeddings", OPTIONAL, "Ollama not running",
                     "File search falls back to keyword matching.")
    if wanted.split(":")[0] not in out:
        return Check("Embeddings", OPTIONAL, f"{wanted} is not pulled",
                     f"ollama pull {wanted}  (file search falls back to "
                     f"keyword matching until then)")
    return Check("Embeddings", READY, wanted)


# -- the machine -----------------------------------------------------------

def check_microphone(timeout: float = 4.0) -> Check:
    try:
        from jarvis.voice.session import _microphone_opens
    except Exception:                                        # noqa: BLE001
        return Check("Microphone", OPTIONAL, "voice extras not installed",
                     "pip install -e '.[voice]'")
    if _microphone_opens(None, timeout=timeout):
        return Check("Microphone", READY, "recording works")
    return Check("Microphone", MISSING,
                 "cannot open the microphone",
                 "System Settings -> Privacy & Security -> Microphone, and "
                 "tick your terminal. The dialog may already be waiting.")


def check_calendar() -> Check:
    from jarvis.brief import agenda

    _events, _due, unavailable = agenda(timeout=8.0)
    if not unavailable:
        return Check("Calendar", READY, "calendar and reminders readable")
    if any("toolchain" in u for u in unavailable):
        return Check("Calendar", OPTIONAL, "no Swift toolchain",
                     "xcode-select --install")
    return Check("Calendar", MISSING, "no access",
                 "System Settings -> Privacy & Security -> Calendars (and "
                 "Reminders). Run `jarvis brief` to raise the dialog.")


def check_profile(broker_root: Path | None = None) -> Check:
    document = (broker_root or Path.cwd()) / "profile.md"
    if document.exists() and document.stat().st_size > 0:
        facts = sum(1 for line in document.read_text().splitlines()
                    if line.startswith("- "))
        return Check("Profile", READY, f"{facts} facts, editable at {document.name}")
    return Check("Profile", MISSING, "this machine has not been scanned",
                 "jarvis scan --deep")


# -- reaching the phone ----------------------------------------------------

def check_pairing(settings) -> Check:
    if not getattr(settings, "access_token", ""):
        return Check("Phone pairing", MISSING, "no access token yet",
                     "jarvis pair")
    return Check("Phone pairing", READY, "token set; run `jarvis pair` for "
                                         "the link")


def check_tailscale() -> Check:
    from jarvis.pairing import tailscale_address

    if tailscale_address() is not None:
        return Check("Private link", READY, "Tailscale is up")
    for candidate in ("/Applications/Tailscale.app", "/usr/local/bin/tailscale"):
        if Path(candidate).exists():
            return Check("Private link", OPTIONAL, "Tailscale installed, not running",
                         "Start Tailscale. Without it the phone only reaches "
                         "your Mac on your own Wi-Fi.")
    return Check("Private link", OPTIONAL, "Tailscale not installed",
                 "Optional: without it the phone reaches your Mac on your "
                 "own Wi-Fi only, and the Watch cannot relay from outside.")


def check_server(port: int = 8765) -> Check:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status",
                                    timeout=2) as response:
            response.read()
        return Check("Server", READY, f"answering on {port}")
    except (urllib.error.URLError, OSError):
        # `jarvis web`, not `jarvis serve`. This check probes /api/status,
        # a port only the web app ever opens; `serve` is the stdio MCP
        # server and would never satisfy it. --host 0.0.0.0 because the
        # person reading this fix is usually trying to reach it from a
        # phone, and the default localhost bind refuses that silently.
        return Check("Server", MISSING, f"nothing on port {port}",
                     "jarvis web --host 0.0.0.0")


# -- the apps --------------------------------------------------------------

def check_overlay() -> Check:
    binary = (Path(__file__).resolve().parent.parent.parent / "overlay"
              / "src-tauri" / "target" / "release" / "jarvis-overlay")
    if binary.exists():
        return Check("Desktop overlay", READY, "built")
    return Check("Desktop overlay", MISSING, "not built",
                 "cd overlay/src-tauri && cargo build --release, "
                 "then `jarvis overlay`")


def check_phone_app() -> Check:
    if not shutil.which("xcodegen"):
        return Check("iPhone app", OPTIONAL, "xcodegen not installed",
                     "brew install xcodegen && cd ios && xcodegen")
    if (Path(__file__).resolve().parent.parent.parent
            / "ios" / "Jarvis.xcodeproj").exists():
        return Check("iPhone app", READY, "project generated")
    return Check("iPhone app", OPTIONAL, "project not generated",
                 "cd ios && xcodegen && open Jarvis.xcodeproj")


# -- all of it -------------------------------------------------------------

def check_voice(settings=None) -> Check:
    """Which voice speaks, and whether a better one is a download away.

    OPTIONAL rather than MISSING: speech works. But every voice macOS
    ships is `compact`, and compact is the whole reason a Mac sounds like
    a Mac — the premium recordings are a different thing entirely, and
    they are free and already on Apple's servers. Nobody discovers that
    by accident, so the checklist that tells you what is not set up is
    the right place to say it.
    """
    from jarvis.voice import voices

    requested = getattr(settings, "voice_name", "") if settings else ""
    chosen = voices.resolve(requested, "en-US")
    if chosen is None:
        return Check("Voice", OPTIONAL, "no speech voices found",
                     "Speech is unavailable on this machine.")

    detail = chosen.describe()
    if requested and chosen.name.casefold() != requested.casefold() \
            and chosen.identifier != requested:
        # The silent-substitution trap, surfaced. Asking for a voice that
        # is not installed returns the default instead of failing, so a
        # settings file naming a missing voice would otherwise look like
        # it had been honoured.
        return Check("Voice", MISSING,
                     f"{detail} — not the {requested!r} you asked for",
                     f"{requested!r} is not installed; pick one of: "
                     + ", ".join(v.name for v in voices.available("en")[:6]))

    advice = voices.better_is_installable("en")
    if advice:
        return Check("Voice", OPTIONAL, detail, f"Optional: {advice}.")
    return Check("Voice", READY, detail)


def run_all(settings, *, root: Path | None = None,
            quick: bool = False) -> list[Check]:
    """Every check, in the order a new user hits them.

    `quick` skips the two probes that can wait on a human — the microphone
    and the calendar — for callers that must not block.
    """
    checks = [check_model(settings), check_embeddings(settings)]
    if not quick:
        checks.append(check_microphone())
        checks.append(check_calendar())
    checks += [check_profile(root), check_voice(settings), check_server(),
               check_pairing(settings), check_tailscale(), check_overlay(),
               check_phone_app()]
    return checks


def render(checks: list[Check]) -> str:
    done = sum(1 for c in checks if c.ok)
    lines = [f"Jarvis setup — {done} of {len(checks)} ready", ""]

    width = max(len(c.name) for c in checks)
    for check in checks:
        mark = {READY: "ok  ", MISSING: "TODO", OPTIONAL: "--  "}[check.status]
        lines.append(f"  {mark}  {check.name.ljust(width)}  {check.detail}")
        if check.fix and not check.ok:
            lines.append(f"        {' ' * width}  {check.fix}")

    pending = [c for c in checks if c.status == MISSING]
    if pending:
        lines += ["", f"Start with: {pending[0].name} — {pending[0].fix}"]
    else:
        lines += ["", "Everything required is ready."]
    return "\n".join(lines)
