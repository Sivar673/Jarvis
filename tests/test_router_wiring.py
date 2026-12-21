"""The router has to be *called*, not merely correct.

A test-plan review found the router was dead code: written, unit-tested,
imported by nothing. Every turn used the single model from settings, voice
included. These tests fail if that happens again.
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from jarvis.llm.router import Router, Task


@pytest.fixture
def agent(tmp_path, monkeypatch):
    from jarvis.audit import AuditLog
    from jarvis.agent import Agent
    from jarvis.broker import Broker
    from jarvis.config import PolicyConfig
    from jarvis.llm import build_provider
    from jarvis.settings import Settings

    # A key must exist for a route to be taken: the router proposes and
    # the provider's own `available()` disposes. Without this the tests
    # would pass against a router that never routed.
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-not-real")
    settings = Settings(path=tmp_path / "settings.json")
    settings.provider = "ollama"
    settings.model = "llama3.1:8b"
    config = PolicyConfig(policy_path=tmp_path / "p.toml",
                          audit_path=tmp_path / "audit.jsonl", roots=[tmp_path])
    broker = Broker(config, audit=AuditLog(config.audit_path))
    provider = build_provider(settings.provider_config())
    router = Router(available=frozenset({"anthropic"}),
                    fallback_provider="ollama", fallback_model="llama3.1:8b")
    return Agent(settings, broker, provider, (), router=router)


def test_a_voice_turn_and_a_deep_turn_do_not_get_the_same_model(agent):
    """The whole point of the router."""
    voice = agent.provider_for(Task.VOICE)
    deep = agent.provider_for(Task.DEEP)
    assert voice.config.model != deep.config.model
    assert voice.config.model == "claude-haiku-5-5"
    assert deep.config.model == "claude-opus-5-5"


def test_effort_reaches_the_provider(agent):
    """Effort is the only depth control on the 5-series; losing it is silent."""
    assert (agent.provider_for(Task.DEEP).config.extra or {})["effort"] == "high"
    assert (agent.provider_for(Task.VOICE).config.extra or {})["effort"] == "low"


def test_a_frozen_config_does_not_silently_defeat_routing(agent):
    """`ProviderConfig` is frozen.

    Building the routed config by assignment raised `FrozenInstanceError`
    inside a broad `except`, so every route fell back to the configured
    model and nothing said so. The symptom was indistinguishable from the
    router not being wired at all.
    """
    routed = agent.provider_for(Task.VOICE)
    assert routed is not agent.provider, "routing fell back silently"


def test_no_task_means_the_configured_provider(agent):
    assert agent.provider_for(None) is agent.provider


def test_an_unavailable_route_degrades_rather_than_failing(tmp_path):
    """A route to a provider with no key must not break the turn."""
    from jarvis.audit import AuditLog
    from jarvis.agent import Agent
    from jarvis.broker import Broker
    from jarvis.config import PolicyConfig
    from jarvis.llm import build_provider
    from jarvis.settings import Settings

    settings = Settings(path=tmp_path / "s.json")
    settings.provider = "ollama"
    config = PolicyConfig(policy_path=tmp_path / "p.toml",
                          audit_path=tmp_path / "a.jsonl", roots=[tmp_path])
    broker = Broker(config, audit=AuditLog(config.audit_path))
    provider = build_provider(settings.provider_config())
    # Claims Anthropic is available; no key exists anywhere.
    router = Router(available=frozenset({"anthropic"}),
                    fallback_provider="ollama", fallback_model="llama3.1:8b")
    agent = Agent(settings, broker, provider, (), router=router)

    import os
    os.environ.pop("ANTHROPIC_API_KEY", None)
    assert agent.provider_for(Task.VOICE) is provider


def test_the_provider_is_resolved_once_per_turn_not_per_round(agent):
    """Caching, and the reason for it.

    A model that changed between tool rounds would leave half a
    conversation written by one model and half by another.
    """
    first = agent.provider_for(Task.CHAT)
    assert agent.provider_for(Task.CHAT) is first


def test_the_web_app_passes_a_task(monkeypatch):
    """The wiring itself: /api/chat must declare what kind of turn it is."""
    from pathlib import Path

    source = (Path(__file__).resolve().parent.parent
              / "src" / "jarvis" / "web" / "app.py").read_text()
    assert "task=Task.CHAT" in source, "/api/chat does not route"


def test_the_voice_path_passes_a_task():
    from pathlib import Path

    source = (Path(__file__).resolve().parent.parent
              / "src" / "jarvis" / "voice" / "responder.py").read_text()
    assert "task=Task.VOICE" in source, "spoken turns do not route"


def test_a_single_command_starts_the_overlay_and_its_broker():
    """The overlay talks to a broker over a unix socket, and nothing
    started that socket.

    Until now the only way to see the overlay was a scratch script in a
    temp directory — which is how I ran it every time, and exactly the kind
    of step that never reaches anyone else's hands.
    """
    from pathlib import Path

    source = (Path(__file__).resolve().parent.parent
              / "src" / "jarvis" / "cli.py").read_text()
    assert '"overlay"' in source, "no `jarvis overlay` command"
    assert "BrokerService" in source, "the command does not start a broker"
    assert "jarvis-overlay" in source, "the command does not start the UI"


def test_the_overlay_command_explains_a_missing_binary():
    """A Tauri binary that was never built is the common first failure."""
    from pathlib import Path

    source = (Path(__file__).resolve().parent.parent
              / "src" / "jarvis" / "cli.py").read_text()
    assert "cargo build --release" in source


def test_a_spoken_request_to_click_does_not_use_the_fast_model(agent, monkeypatch):
    """The upgrade has to happen in `respond`, not just be computable.

    `wants_control` being right is worth nothing if the turn never consults
    it: the provider is chosen once, before the first round, so a GUI
    request that is not recognised there has already been answered by the
    model that cannot do it. Deleting the upgrade from `respond` leaves
    every other test in this suite passing, which is why this one exists.
    """
    from jarvis.agent import Agent
    from jarvis.broker import TurnContext
    from jarvis.device import host

    used: list[str] = []

    def fake_stream(self, messages, on_chunk, provider=None):
        inner = getattr(provider, "_providers", [provider])[0]
        used.append(inner.config.model)
        return "done", []

    monkeypatch.setattr(Agent, "_stream", fake_stream)
    turn = TurnContext(user_present=True, device=host())

    agent.respond("click the Submit button", turn, task=Task.VOICE)
    agent.respond("what is the capital of Peru", turn, task=Task.VOICE)

    assert len(used) == 2, used
    click_model, question_model = used
    assert click_model != question_model, (
        f"both turns used {click_model}; the click was not upgraded")

    control = agent.provider_for(Task.CONTROL)
    expected = getattr(control, "_providers", [control])[0].config.model
    assert click_model == expected
