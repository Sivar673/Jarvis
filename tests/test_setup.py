"""The first-run checklist.

The point of this module is that it *probes* rather than instructs, so the
tests are mostly about probes that fail honestly: a thing that is missing
must say which, and a thing that is merely optional must not be reported as
broken.
"""

from __future__ import annotations

import subprocess

import pytest

from jarvis.setup import (MISSING, OPTIONAL, READY, Check, check_calendar,
                          check_embeddings, check_microphone, check_model,
                          check_server, render, run_all)


class FakeSettings:
    def __init__(self, **kw):
        self.provider = kw.get("provider", "ollama")
        self.model = kw.get("model", "llama3.1:8b")
        self.api_key = kw.get("api_key", "")
        self.access_token = kw.get("access_token", "")
        self.rag = type("R", (), {"embed_model": "nomic-embed-text"})()


# -- the model -------------------------------------------------------------

def test_no_provider_is_missing_not_ready():
    check = check_model(FakeSettings(provider="echo"))
    assert check.status == MISSING
    assert "wizard" in check.fix or "ANTHROPIC" in check.fix


def test_a_model_that_is_not_pulled_names_the_pull_command(monkeypatch):
    """The commonest Ollama failure, and the fix is one line."""
    monkeypatch.setattr("jarvis.setup._run",
                        lambda *a, **k: (0, "NAME\nllama3.2:latest\n"))
    check = check_model(FakeSettings(model="llama3.1:8b"))
    assert check.status == MISSING
    assert check.fix == "ollama pull llama3.1:8b"


def test_ollama_not_installed_is_distinguished_from_not_running(monkeypatch):
    """Different problems, different fixes, and `ollama list` fails for
    both — so the exit code has to be read, not just the failure."""
    monkeypatch.setattr("jarvis.setup._run", lambda *a, **k: (127, ""))
    assert "brew install" in check_model(FakeSettings()).fix

    monkeypatch.setattr("jarvis.setup._run", lambda *a, **k: (1, "refused"))
    assert check_model(FakeSettings()).fix == "ollama serve"


def test_a_hosted_provider_accepts_a_key_from_the_environment(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    check = check_model(FakeSettings(provider="anthropic",
                                     model="claude-opus-5-5"))
    assert check.status == READY


def test_a_hosted_provider_with_no_key_anywhere_is_missing(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    check = check_model(FakeSettings(provider="anthropic", model="x"))
    assert check.status == MISSING


# -- optional is not broken ------------------------------------------------

def test_missing_embeddings_is_optional_not_missing(monkeypatch):
    """Search still works without it. Calling this broken would send a
    new user chasing a problem they do not have."""
    monkeypatch.setattr("jarvis.setup._run", lambda *a, **k: (0, "NAME\nllama3.1:8b\n"))
    check = check_embeddings(FakeSettings())
    assert check.status == OPTIONAL
    assert "keyword" in check.fix


def test_a_missing_toolchain_for_the_calendar_is_optional(monkeypatch):
    monkeypatch.setattr("jarvis.brief.agenda",
                        lambda **k: ([], [], ["calendar and reminders: no "
                                              "Swift toolchain to build it"]))
    check = check_calendar()
    assert check.status == OPTIONAL
    assert "xcode-select" in check.fix


def test_a_blocked_calendar_is_missing_and_says_where_to_click(monkeypatch):
    monkeypatch.setattr("jarvis.brief.agenda",
                        lambda **k: ([], [], ["calendar: Jarvis has no access"]))
    check = check_calendar()
    assert check.status == MISSING
    assert "Privacy & Security" in check.fix


# -- probes do not hang ----------------------------------------------------

def test_the_microphone_probe_is_bounded(monkeypatch):
    """PortAudio's open cannot be cancelled. A probe that waits forever is
    worse than one that reports it gave up, because giving up *is* the
    answer: a dialog is waiting."""
    seen = {}

    def record(device, timeout):
        seen["timeout"] = timeout
        return False

    monkeypatch.setattr("jarvis.voice.session._microphone_opens", record)
    check = check_microphone(timeout=2.0)
    assert seen["timeout"] == 2.0
    assert check.status == MISSING
    assert "may already be waiting" in check.fix


def test_a_dead_server_is_reported_rather_than_raising(monkeypatch):
    check = check_server(port=1)          # nothing listens on port 1
    assert check.status == MISSING
    assert check.fix == "jarvis web --host 0.0.0.0"


def test_quick_mode_skips_the_two_probes_that_wait_on_a_human():
    quick = {c.name for c in run_all(FakeSettings(), quick=True)}
    assert "Microphone" not in quick and "Calendar" not in quick


# -- the report ------------------------------------------------------------

def test_the_report_names_the_first_thing_to_do():
    checks = [Check("A", READY, "fine"),
              Check("B", MISSING, "broken", "do this"),
              Check("C", MISSING, "also broken", "then this")]
    text = render(checks)
    assert "Start with: B — do this" in text


def test_an_all_optional_report_says_everything_required_is_ready():
    checks = [Check("A", READY), Check("B", OPTIONAL, "nice to have", "later")]
    assert "Everything required is ready." in render(checks)


def test_optional_items_are_not_counted_as_failures():
    checks = [Check("A", READY), Check("B", OPTIONAL)]
    assert "1 of 2 ready" in render(checks)
    assert "Start with" not in render(checks)


# -- the command -----------------------------------------------------------

def test_the_command_exists_and_runs():
    done = subprocess.run(
        [".venv/bin/jarvis", "--policy", "policy.toml", "setup", "--quick"],
        capture_output=True, text=True, timeout=120, shell=False)
    assert "Jarvis setup" in done.stdout
    assert done.returncode in (0, 1), done.stderr[-500:]


def test_every_fix_that_names_a_jarvis_command_names_a_real_one():
    """Catches a fix that names a command the CLI does not have.

    It does NOT catch a fix that names the wrong *real* command — the
    `jarvis serve` bug this file also guards against was a real subcommand,
    just the stdio MCP server rather than the web app whose port the check
    probes. Only the per-check assertions above pin that down, because only
    they know which command is supposed to satisfy which probe.

    What this does catch is the easy half: a renamed or invented
    subcommand. `jarvis setup` is the one screen someone reads when
    nothing works, so a fix on it that cannot even be typed is the worst
    possible time to be wrong.
    """
    import argparse
    from jarvis import cli

    real: set[str] = set()
    recorder = argparse.ArgumentParser()
    sub = recorder.add_subparsers()
    seen = []

    original = argparse._SubParsersAction.add_parser

    def spy(self, name, **kwargs):
        seen.append(name)
        return original(self, name, **kwargs)

    argparse._SubParsersAction.add_parser = spy
    try:
        try:
            cli.main(["--help"])
        except SystemExit:
            pass
    finally:
        argparse._SubParsersAction.add_parser = original
    real = set(seen)

    assert "web" in real and "setup" in real, f"parser not captured: {real}"

    checks = [check_server(port=1)]
    for check in run_all(FakeSettings(), quick=True):
        checks.append(check)

    for check in checks:
        fix = (check.fix or "").strip()
        if not fix.startswith("jarvis "):
            continue
        word = fix.split()[1]
        assert word in real, (
            f"{check.name} tells the user to run `{fix}`, but "
            f"`jarvis {word}` is not a real subcommand. Real ones: "
            f"{sorted(real)}")
