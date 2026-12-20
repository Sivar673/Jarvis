"""The Anthropic provider's wire format, and the router's decisions.

The provider is tested against a fake transport rather than the network:
every one of Claude's four differences from the OpenAI shape is a silent
failure if you get it wrong, so each gets an assertion.
"""

from __future__ import annotations

import json

import httpx
import pytest

from jarvis.llm.base import Message, ProviderConfig
from jarvis.llm.providers import AnthropicProvider
from jarvis.llm.router import Router, Task


def _sse(*frames: dict) -> bytes:
    return b"".join(f"data: {json.dumps(f)}\n\n".encode() for f in frames)


def _provider(monkeypatch, handler) -> AnthropicProvider:
    """An AnthropicProvider whose httpx.stream is served locally."""
    import jarvis.llm.providers as mod

    transport = httpx.MockTransport(handler)

    def fake_stream(method, url, **kwargs):
        client = httpx.Client(transport=transport)
        return client.stream(method, url, **kwargs)

    monkeypatch.setattr(mod.httpx, "stream", fake_stream)
    return AnthropicProvider(ProviderConfig(name="anthropic", api_key="k-test",
                                            max_tokens=1024))


def test_the_system_prompt_goes_beside_the_conversation_not_inside_it(monkeypatch):
    """Sent as a message it is ignored, and the whole tool contract with it."""
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(json.loads(request.content))
        return httpx.Response(200, content=_sse({"type": "message_stop"}))

    provider = _provider(monkeypatch, handler)
    list(provider.generate([Message(role="system", content="You are Jarvis."),
                            Message(role="user", content="hi")]))

    assert seen["system"] == "You are Jarvis."
    assert [m["role"] for m in seen["messages"]] == ["user"]


def test_several_system_messages_are_joined_rather_than_dropped(monkeypatch):
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(json.loads(request.content))
        return httpx.Response(200, content=_sse({"type": "message_stop"}))

    provider = _provider(monkeypatch, handler)
    list(provider.generate([Message(role="system", content="One."),
                            Message(role="system", content="Two."),
                            Message(role="user", content="hi")]))
    assert "One." in seen["system"] and "Two." in seen["system"]


def test_max_tokens_is_always_sent(monkeypatch):
    """Required by the API: omitting it is a 400, not a default."""
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(json.loads(request.content))
        return httpx.Response(200, content=_sse({"type": "message_stop"}))

    provider = _provider(monkeypatch, handler)
    list(provider.generate([Message(role="user", content="hi")]))
    assert seen["max_tokens"] == 1024


def test_tools_use_input_schema_and_a_legal_name(monkeypatch):
    """Claude rejects a tool name containing a dot."""
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(json.loads(request.content))
        return httpx.Response(200, content=_sse({"type": "message_stop"}))

    provider = _provider(monkeypatch, handler)
    list(provider.generate(
        [Message(role="user", content="read it")],
        tools=[{"name": "fs.read", "description": "read a file",
                "parameters": {"type": "object", "properties": {}}}]))

    tool = seen["tools"][0]
    assert "input_schema" in tool and "parameters" not in tool
    assert "." not in tool["name"], f"illegal tool name {tool['name']!r}"


def test_text_and_tool_calls_come_back_off_the_stream(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=_sse(
            {"type": "content_block_delta", "index": 0,
             "delta": {"type": "text_delta", "text": "Reading "}},
            {"type": "content_block_delta", "index": 0,
             "delta": {"type": "text_delta", "text": "it."}},
            {"type": "content_block_start", "index": 1,
             "content_block": {"type": "tool_use", "name": "fs_read"}},
            {"type": "content_block_delta", "index": 1,
             "delta": {"type": "input_json_delta",
                       "partial_json": '{"path":'}},
            {"type": "content_block_delta", "index": 1,
             "delta": {"type": "input_json_delta",
                       "partial_json": '"notes.md"}'}},
            {"type": "message_stop"}))

    provider = _provider(monkeypatch, handler)
    chunks = list(provider.generate([Message(role="user", content="read")]))

    assert "".join(c.text for c in chunks) == "Reading it."
    calls = [c for chunk in chunks for c in chunk.tool_calls]
    assert len(calls) == 1
    assert calls[0].name == "fs.read", "wire name was not mapped back"
    assert calls[0].args == {"path": "notes.md"}


def test_an_http_error_never_echoes_the_request_body(monkeypatch):
    """The body carries the system prompt and the user's data."""
    from jarvis.llm.base import LLMError

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400, json={"error": {"message": "bad request: SECRET-PROMPT-TEXT"}})

    provider = _provider(monkeypatch, handler)
    with pytest.raises(LLMError) as caught:
        list(provider.generate([Message(role="user", content="hi")]))
    assert "SECRET-PROMPT-TEXT" not in str(caught.value)
    assert "400" in str(caught.value)


def test_effort_is_sent_when_the_router_asks_for_it(monkeypatch):
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(json.loads(request.content))
        return httpx.Response(200, content=_sse({"type": "message_stop"}))

    import jarvis.llm.providers as mod
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(mod.httpx, "stream",
                        lambda m, u, **kw: httpx.Client(transport=transport)
                        .stream(m, u, **kw))
    provider = AnthropicProvider(ProviderConfig(
        name="anthropic", api_key="k", max_tokens=512,
        extra={"effort": "high"}))
    list(provider.generate([Message(role="user", content="hi")]))
    assert seen["output_config"] == {"effort": "high"}


# -- the router ------------------------------------------------------------

def test_voice_is_cheap_and_deep_work_is_not():
    router = Router(available=frozenset({"anthropic"}))
    assert router.route(Task.VOICE).model == "claude-haiku-5-5"
    assert router.route(Task.DEEP).model == "claude-opus-5-5"
    assert router.route(Task.DEEP).effort == "high"


def test_indexing_never_leaves_the_machine():
    """No key combination may route embeddings to a hosted provider."""
    for keys in ([], ["anthropic"], ["groq"], ["gemini"],
                 ["anthropic", "groq", "gemini", "openrouter"]):
        route = Router(available=frozenset(keys)).route(Task.INDEX)
        assert route.provider == "ollama", f"{keys} sent indexing to {route.provider}"


def test_without_a_key_it_degrades_and_says_so():
    """Asserts the property, not the prose.

    This used to match the literal phrase "no hosted key", which made it a
    test of the wording rather than of the degradation. What has to hold is
    that the reason names what was missing and that it was not silent.
    """
    route = Router().route(Task.DEEP)
    assert route.provider == "ollama"
    assert route.why, "a downgrade with no stated reason is a silent one"
    assert "key" in route.why.lower()
    assert "anthropic" in route.why.lower(), (
        f"the reason does not name the provider that was missing: {route.why!r}")


def test_groq_stands_in_when_anthropic_is_absent():
    route = Router(available=frozenset({"groq"})).route(Task.CHAT)
    assert route.provider == "groq"
    assert "anthropic" in route.why.lower(), (
        f"the reason does not name what was skipped: {route.why!r}")
    assert "groq" in route.why.lower(), (
        f"the reason does not name what answered instead: {route.why!r}")


def test_an_override_wins():
    pinned = Router(available=frozenset({"anthropic"}),
                    overrides={Task.VOICE: __import__(
                        "jarvis.llm.router", fromlist=["Route"]).Route(
                        "ollama", "llama3.2", why="pinned")})
    assert pinned.route(Task.VOICE).provider == "ollama"


# -- configurable provider preference -------------------------------------

def test_configuring_nothing_routes_exactly_as_before():
    """The compatibility guarantee, asserted rather than assumed.

    Introducing preferences must not move a single existing route. This
    compares an unconfigured router against one given the old hardcoded
    order explicitly, for every task and every combination of keys.
    """
    from itertools import combinations

    from jarvis.llm.router import DEFAULT_PREFERENCE

    explicit = {t: DEFAULT_PREFERENCE for t in Task}
    for size in range(len(("anthropic", "groq", "openrouter", "gemini")) + 1):
        for keys in combinations(("anthropic", "groq", "openrouter", "gemini"), size):
            plain = Router(available=frozenset(keys))
            configured = Router(available=frozenset(keys), preferences=explicit)
            for task in Task:
                assert plain.route(task) == configured.route(task), (
                    f"{task.value} with {keys} diverged")


def test_a_preference_sends_one_task_elsewhere_without_moving_the_others():
    """The actual feature: Gemini for speech, Anthropic for deep work."""
    r = Router(available=frozenset({"anthropic", "gemini"}),
               preferences={Task.VOICE: ("gemini", "anthropic")})

    assert r.route(Task.VOICE).provider == "gemini"
    assert r.route(Task.DEEP).provider == "anthropic"
    assert r.route(Task.CHAT).provider == "anthropic"


def test_a_preference_still_falls_through_when_the_key_is_missing():
    r = Router(available=frozenset({"anthropic"}),
               preferences={Task.VOICE: ("gemini", "anthropic")})
    route = r.route(Task.VOICE)
    assert route.provider == "anthropic"
    assert "gemini" in route.why.lower(), (
        f"skipping Gemini was not explained: {route.why!r}")


def test_a_preference_cannot_move_indexing_off_the_machine():
    """The one route that is not configurable, for the reason in router.py."""
    for order in (("anthropic",), ("gemini", "anthropic"), ("groq",)):
        r = Router(available=frozenset({"anthropic", "gemini", "groq"}),
                   preferences={Task.INDEX: order})
        assert r.route(Task.INDEX).provider == "ollama", (
            f"preferences {order} moved indexing to a hosted provider")


def test_a_typo_in_a_provider_name_is_refused_not_ignored():
    """Silently dropping it is the worst outcome: the user believes the
    route exists, the router uses the default, and nothing says so."""
    import pytest

    from jarvis.settings import RoutingSettings

    with pytest.raises(ValueError) as exc:
        RoutingSettings(voice=["anthropik"]).as_preferences()
    assert "anthropik" in str(exc.value)
    assert "anthropic" in str(exc.value), "the error should list valid names"

    # And a correct one still parses.
    assert RoutingSettings(voice=["gemini", "ollama"]).as_preferences() == {
        Task.VOICE: ("gemini", "ollama")}


def test_local_needs_no_key_to_be_chosen_by_preference():
    """Someone may want voice local on purpose — latency, or privacy.

    Asserting only the provider is not enough: when the list is exhausted
    the router degrades to local anyway, so a bug that treats the local
    provider as needing a key produces the same provider by a different
    path. The reason is what tells them apart, so it is what is asserted.
    """
    r = Router(available=frozenset({"anthropic"}),
               preferences={Task.VOICE: ("ollama",)})
    route = r.route(Task.VOICE)
    assert route.provider == "ollama"
    assert "no key" not in route.why.lower(), (
        "local was degraded into rather than chosen: the local provider "
        f"needs no key and nothing was skipped — {route.why!r}")
    assert r.route(Task.CHAT).provider == "anthropic"
