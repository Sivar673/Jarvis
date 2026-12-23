"""Gemini's native function calling, against a fake transport.

`GeminiProvider` never declared `supports_tools`, so it inherited False from
`Provider` and every turn handed the model all 46 tools as prompt text to
answer in a text protocol it had to imitate. It had native function calling
the whole time. These tests pin the four things that are silent failures if
the wire format is wrong — the declarations are sent, they are sent in the
subset Gemini parses, the calls come back out of the stream, and the names
round-trip — plus the one the live API taught us, which is that an unknown
schema keyword is fatal rather than ignored.

The 400 body quoted in `test_a_fatal_schema_keyword_never_reaches_the_wire`
is the real one, from a probe against generativelanguage.googleapis.com.
"""

from __future__ import annotations

import json

import httpx
import pytest

from jarvis.llm.base import Message, ProviderConfig, tool_name_from_wire
from jarvis.llm.providers import GeminiProvider, _gemini_schema


def _sse(*frames: dict) -> bytes:
    return b"".join(f"data: {json.dumps(f)}\n\n".encode() for f in frames)


def _text(*parts: dict) -> dict:
    return {"candidates": [{"content": {"parts": list(parts)}}]}


def _provider(monkeypatch, handler) -> GeminiProvider:
    import jarvis.llm.providers as mod

    transport = httpx.MockTransport(handler)

    def fake_stream(method, url, **kwargs):
        return httpx.Client(transport=transport).stream(method, url, **kwargs)

    monkeypatch.setattr(mod.httpx, "stream", fake_stream)
    return GeminiProvider(ProviderConfig(name="gemini", model="gemini-test",
                                         api_key="k-test"))


TOOLS = [{"name": "fs.list",
          "description": "List a directory. (permission tier: auto)",
          "parameters": {"type": "object",
                         "properties": {"path": {"type": "string"}},
                         "required": ["path"]}}]


def test_gemini_declares_that_it_has_function_calling():
    """The bug itself: the attribute was absent, so the base class said no.

    Asserted on the class rather than through a call because that is where
    the defect lived — an instance that happened to work would not prove the
    agent takes the native route, since the agent reads the attribute."""
    assert GeminiProvider.supports_tools is True


def test_the_tools_reach_the_request(monkeypatch):
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(json.loads(request.content))
        return httpx.Response(200, content=_sse(_text({"text": "ok"})))

    provider = _provider(monkeypatch, handler)
    list(provider.generate([Message("user", "hi")], TOOLS))

    declarations = seen["tools"][0]["functionDeclarations"]
    assert [d["name"] for d in declarations] == ["fs_list"]
    assert declarations[0]["parameters"]["required"] == ["path"]
    assert "List a directory" in declarations[0]["description"]


def test_a_turn_with_no_tools_sends_no_tools_field(monkeypatch):
    """An empty `tools` array is not the same as none, and Gemini says so."""
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(json.loads(request.content))
        return httpx.Response(200, content=_sse(_text({"text": "ok"})))

    provider = _provider(monkeypatch, handler)
    list(provider.generate([Message("user", "hi")], None))
    assert "tools" not in seen
    list(provider.generate([Message("user", "hi")], []))
    assert "tools" not in seen


def test_a_call_comes_back_as_a_tool_call_not_as_text(monkeypatch):
    """The whole point. Before this, a functionCall part was dropped on the
    floor: the loop only looked at `text`, so the model's call vanished and
    the turn looked like a model that had refused to answer."""
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=_sse(
            _text({"functionCall": {"name": "fs_list",
                                    "args": {"path": "/tmp"}}})))

    provider = _provider(monkeypatch, handler)
    chunks = list(_provider_generate(provider))
    calls = [c for chunk in chunks for c in chunk.tool_calls]

    assert len(calls) == 1
    assert calls[0].name == "fs.list", "the wire name must be translated back"
    assert calls[0].args == {"path": "/tmp"}
    assert "".join(c.text for c in chunks) == "", (
        "a call is not prose; leaking it as text is what the salvage path "
        "exists to clean up, and it should not have to here")


def _provider_generate(provider: GeminiProvider):
    return provider.generate([Message("user", "list /tmp")], TOOLS)


def test_text_and_calls_in_one_stream_both_survive(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=_sse(
            _text({"text": "Let me look. "}),
            _text({"functionCall": {"name": "fs_list", "args": {"path": "/"}}}),
        ))

    provider = _provider(monkeypatch, handler)
    chunks = list(_provider_generate(provider))
    assert "".join(c.text for c in chunks) == "Let me look. "
    assert [c.name for chunk in chunks for c in chunk.tool_calls] == ["fs.list"]


def test_a_call_with_no_arguments_is_still_a_call(monkeypatch):
    """Gemini omits `args` entirely for a no-argument tool. Reading that as
    a missing field and skipping the call would strand every such tool."""
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=_sse(
            _text({"functionCall": {"name": "system_now"}})))

    provider = _provider(monkeypatch, handler)
    calls = [c for chunk in _provider_generate(provider) for c in chunk.tool_calls]
    assert len(calls) == 1 and calls[0].args == {}


def test_a_nameless_call_is_ignored_rather_than_dispatched(monkeypatch):
    """A `functionCall: {}` must not become a call on the empty-string tool."""
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=_sse(_text({"functionCall": {}})))

    provider = _provider(monkeypatch, handler)
    assert not [c for chunk in _provider_generate(provider)
                for c in chunk.tool_calls]


def test_a_fatal_schema_keyword_never_reaches_the_wire(monkeypatch):
    """Measured against the live API, this exact body comes back:

        Invalid JSON payload received. Unknown name "additionalProperties"
        at 'tools[0].function_declarations[0].parameters': Cannot find field.

    It is a 400 on the whole request, not a warning about one field, so one
    tool spec carrying a JSON Schema keyword takes down all 46 together.
    """
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.update(body)
        flat = json.dumps(body["tools"])
        for fatal in ("additionalProperties", "$schema"):
            if fatal in flat:
                return httpx.Response(400, json={"error": {
                    "code": 400,
                    "message": f'Invalid JSON payload received. Unknown name '
                               f'"{fatal}" at \'tools[0]\': Cannot find field.'}})
        return httpx.Response(200, content=_sse(_text({"text": "ok"})))

    provider = _provider(monkeypatch, handler)
    dirty = [{"name": "fs.list", "description": "List.",
              "parameters": {"type": "object",
                             "$schema": "http://json-schema.org/draft-07/schema#",
                             "additionalProperties": False,
                             "properties": {"path": {"type": "string"}},
                             "required": ["path"]}}]
    # Must not raise: the sanitiser is what keeps this a 200.
    list(provider.generate([Message("user", "hi")], dirty))
    params = seen["tools"][0]["functionDeclarations"][0]["parameters"]
    assert params == {"type": "object",
                      "properties": {"path": {"type": "string"}},
                      "required": ["path"]}


def test_the_sanitiser_keeps_what_gemini_documents_and_drops_the_rest():
    """`title` and `pattern` are accepted by the live API and carry meaning;
    dropping them would quietly loosen every schema that uses one."""
    cleaned = _gemini_schema({
        "type": "object",
        "title": "args",
        "additionalProperties": False,
        "oneOf": [{"type": "string"}],
        "properties": {"path": {"type": "string", "pattern": "^/",
                                "description": "Absolute.", "x-vendor": 1}},
        "required": ["path"],
    })
    assert cleaned == {
        "type": "object", "title": "args",
        "properties": {"path": {"type": "string", "pattern": "^/",
                                "description": "Absolute."}},
        "required": ["path"],
    }


def test_the_sanitiser_reaches_nested_schemas():
    """A fatal keyword one level down is just as fatal as one at the top."""
    cleaned = _gemini_schema({
        "type": "object",
        "properties": {
            "paths": {"type": "array",
                      "items": {"type": "object",
                                "additionalProperties": False,
                                "properties": {"p": {"type": "string",
                                                     "$comment": "no"}}}},
            "mode": {"anyOf": [{"type": "string", "additionalProperties": True},
                               {"type": "integer"}]},
        },
    })
    assert "additionalProperties" not in json.dumps(cleaned)
    assert "$comment" not in json.dumps(cleaned)
    assert cleaned["properties"]["paths"]["items"]["properties"] == {
        "p": {"type": "string"}}
    assert len(cleaned["properties"]["mode"]["anyOf"]) == 2


def test_every_real_tool_name_survives_the_round_trip():
    """`tool_name_from_wire` replaces the *first* underscore with a dot, so a
    namespace containing one would come back wrong. None does today; this
    fails the day someone adds `my_server.do_thing`."""
    from jarvis.llm.base import tool_name_to_wire
    for name in ("fs.list", "gui.inspect_tree", "screen.capture",
                 "agenda.today", "app.launch", "window.focus"):
        assert tool_name_from_wire(tool_name_to_wire(name)) == name
