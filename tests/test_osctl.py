"""Processes, applications, clipboard and system control.

These touch the real machine, so the tests are split: the refusals and the
boundary logic are exercised everywhere, and the verbs that actually move
windows or launch apps are checked for shape rather than driven, because a
test suite that opens Safari is a test suite nobody runs twice.
"""

from __future__ import annotations

import os

import pytest

from jarvis.broker import Broker
from jarvis.config import PolicyConfig, ToolRule
from jarvis.device import host
from jarvis.osadapter import Unsupported, current
from jarvis.osadapter.base import OSAdapter, WindowInfo
from jarvis.provenance import TurnContext
from jarvis.servers import osctl
from jarvis.tiers import Origin, Tier


@pytest.fixture
def env(tmp_path):
    root = (tmp_path / "work").resolve()
    root.mkdir(parents=True)
    (root / "doc.txt").write_text("hello")
    config = PolicyConfig(
        roots=[root],
        tool_rules=[ToolRule(tool="*", tier=Tier.AUTO)],
        audit_path=tmp_path / "audit.jsonl",
        killswitch_path=tmp_path / "HALTED",
        queue_path=tmp_path / "queue.jsonl",
        memory_path=root / "memory.jsonl",
    )
    broker = Broker(config)
    return {"root": root, "tmp": tmp_path, "broker": broker,
            "server": osctl.build(broker)}


def run(env, tool, **args):
    turn = TurnContext(user_present=True, device=host())
    return env["server"].dispatch(tool, args, turn,
                                  origin=Origin.USER_DIRECTED).text


# -- the refusals that matter ----------------------------------------------


def test_process_kill_refuses_jarvis_itself(env):
    """Killing the host ends the turn before the reason reaches the log."""
    out = run(env, "process.kill", pid=os.getpid())
    assert "refused" in out and "Jarvis itself" in out


def test_process_kill_refuses_every_ancestor(env):
    from jarvis.servers.osctl import protected_pids

    protected = protected_pids()
    assert os.getpid() in protected
    assert 1 in protected
    for pid in protected:
        assert "refused" in run(env, "process.kill", pid=pid)


def test_app_launch_refuses_a_path_as_a_name(env):
    """An executable path is shell.run with extra steps."""
    out = run(env, "app.launch", name="/Applications/Calculator.app")
    assert "refused" in out and "shell.run" in out


def test_app_launch_refuses_a_file_outside_the_roots(env):
    outside = env["tmp"] / "elsewhere.txt"
    outside.write_text("not yours")
    assert "outside every declared root" in run(env, "app.launch",
                                                path=str(outside))


def test_app_launch_needs_one_of_name_or_path(env):
    assert "refused" in run(env, "app.launch")


def test_open_url_refuses_non_http_schemes(env):
    """`file:` would reach outside the roots without passing a path check."""
    for url in ("file:///etc/passwd", "javascript:alert(1)",
                "data:text/html,<script>"):
        out = run(env, "system.open_url", url=url)
        assert "refused" in out, f"{url} was not refused"
        assert "http and https" in out


# -- read-only verbs run for real ------------------------------------------


def test_process_list_returns_this_process(env):
    out = run(env, "process.list")
    assert "PID" in out and "NAME" in out
    assert len(out.splitlines()) > 1


def test_process_list_filters_by_name(env):
    out = run(env, "process.list", filter="python")
    assert "python" in out.casefold() or out == "no matches"


def test_process_inspect_reports_this_process(env):
    out = run(env, "process.inspect", pid=os.getpid())
    assert f"pid     {os.getpid()}" in out
    assert "cmdline" in out and "memory" in out


def test_process_inspect_handles_a_dead_pid(env):
    assert "no process" in run(env, "process.inspect", pid=999_999)


def test_system_info_reports_the_machine(env):
    out = run(env, "system.info")
    assert "cpu" in out and "memory" in out and "disk" in out


def test_clipboard_round_trips(env):
    marker = "jarvis-clipboard-test-8471"
    run(env, "clipboard.write", text=marker)
    assert marker in run(env, "clipboard.read")


# -- the adapter layer ------------------------------------------------------


def test_the_adapter_matches_this_platform():
    import sys

    adapter = current()
    expected = ("macos" if sys.platform == "darwin"
                else "windows" if sys.platform.startswith("win")
                else "unsupported")
    assert adapter.name == expected


def test_an_unsupported_platform_refuses_by_name_not_by_crash():
    """A tool that gets an empty window list cannot tell "no windows" from
    "no support". One that gets a refusal naming the platform can say so."""
    base = OSAdapter()
    with pytest.raises(Unsupported) as raised:
        base.list_windows()
    assert "listing windows" in str(raised.value)


def test_tools_report_an_unsupported_platform_cleanly(env, monkeypatch):
    import jarvis.servers.osctl as module

    monkeypatch.setattr(module, "current", lambda: OSAdapter())
    server = module.build(env["broker"])
    turn = TurnContext(user_present=True, device=host())
    out = server.dispatch("window.list", {}, turn,
                          origin=Origin.USER_DIRECTED).text
    assert "not supported" in out


def test_window_list_shape_without_driving_the_desktop(env, monkeypatch):
    """The real call needs macOS Accessibility, which is a human in System
    Settings. The formatting is testable without it."""
    import jarvis.servers.osctl as module

    class Fake(OSAdapter):
        name = "fake"

        def list_windows(self):
            return [WindowInfo(handle="w0", title="notes.md — Editor",
                               app="Editor", bounds=(10, 20, 800, 600),
                               focused=True)]

    monkeypatch.setattr(module, "current", lambda: Fake())
    server = module.build(env["broker"])
    turn = TurnContext(user_present=True, device=host())
    out = server.dispatch("window.list", {}, turn,
                          origin=Origin.USER_DIRECTED).text
    assert "[w0]" in out and "Editor" in out and "800x600 at 10,20" in out
    assert out.startswith("*"), "the focused window is not marked"


# -- policy ----------------------------------------------------------------


def test_reading_is_auto_and_acting_is_confirm():
    from pathlib import Path

    from jarvis.config import load

    config = load(Path(__file__).resolve().parents[1] / "policy.toml")
    for tool in ("process.list", "process.inspect", "window.list",
                 "app.list", "clipboard.read", "system.info"):
        assert config.tier_for_tool(tool, {})[0] is Tier.AUTO, tool
    for tool in ("process.kill", "app.launch", "app.quit", "window.focus",
                 "clipboard.write", "system.notify", "system.open_url"):
        assert config.tier_for_tool(tool, {})[0] is Tier.CONFIRM, tool


def test_destructive_os_verbs_are_withheld_from_copilot():
    from jarvis.autonomy import _is_destructive

    assert _is_destructive("process.kill")
    assert _is_destructive("app.quit")
    assert not _is_destructive("window.focus")
