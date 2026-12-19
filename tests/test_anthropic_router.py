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
    route = Router().route(Task.DEEP)
    assert route.provider == "ollama"
    assert "no hosted key" in route.why


def test_groq_stands_in_when_anthropic_is_absent():
    route = Router(available=frozenset({"groq"})).route(Task.CHAT)
    assert route.provider == "groq"
    assert "no Anthropic key" in route.why


def test_an_override_wins():
    pinned = Router(available=frozenset({"anthropic"}),
                    overrides={Task.VOICE: __import__(
                        "jarvis.llm.router", fromlist=["Route"]).Route(
                        "ollama", "llama3.2", why="pinned")})
    assert pinned.route(Task.VOICE).provider == "ollama"
