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


def test_gemini_ids_are_pinned_and_not_retired():
    """The id that shipped here before, gemini-2.0-flash, was retired.

    Nothing had ever routed to Gemini, so the first real request 404'd. Two
    properties keep that from recurring: the ids are pinned rather than
    aliased, and they are not preview.
    """
    from jarvis.llm.router import _GEMINI

    for task, model in _GEMINI.items():
        assert not model.endswith("-latest"), (
            f"{task.value} uses the alias {model!r}; an alias changes the "
            "model under a running assistant with nobody deciding to")
        assert "preview" not in model, (
            f"{task.value} uses the preview id {model!r}, which can be "
            "withdrawn without notice")
        assert not model.startswith("gemini-2.0"), (
            f"{task.value} uses {model!r}, which is retired and returns 404")
        assert model.startswith("gemini-"), f"{model!r} is not a Gemini id"


# -- runtime failover, not just missing keys ------------------------------

def _chunks(*texts):
    from jarvis.llm.base import Chunk
    return [Chunk(text=t) for t in texts]


class _Fails:
    """Raises before saying anything."""

    name = "flaky"
    supports_tools = False
    config = None

    def __init__(self, message="503 high demand"):
        self.message = message
        self.calls = 0

    def available(self):
        return True, "key present"

    def generate(self, messages, tools=None):
        self.calls += 1
        raise RuntimeError(self.message)
        yield  # pragma: no cover - generator marker


class _Works:
    name = "solid"
    supports_tools = False
    config = None

    def __init__(self, *texts):
        self.texts = texts or ("fine",)
        self.calls = 0

    def available(self):
        return True, "key present"

    def generate(self, messages, tools=None):
        self.calls += 1
        yield from _chunks(*self.texts)


def test_a_busy_model_falls_through_to_the_next_provider():
    """A valid key is not a promise of an answer.

    gemini-3.8-flash returns 503 "experiencing high demand" with a perfectly
    good key, and before this the turn simply failed — the preference list
    only ever covered a missing key, never a provider that was there and
    declined.
    """
    from jarvis.llm.providers import FailoverProvider

    busy, spare = _Fails(), _Works("the answer")
    out = "".join(c.text for c in FailoverProvider([busy, spare]).generate([]))

    assert out == "the answer"
    assert busy.calls == 1 and spare.calls == 1


def test_failover_stops_once_the_answer_has_started():
    """Switching mid-reply would splice two answers together.

    The user would hear the first half of one and the whole of another,
    which is worse than a truncated reply. So a failure after the first
    token is raised rather than recovered.
    """
    import pytest

    from jarvis.llm.base import Chunk
    from jarvis.llm.providers import FailoverProvider

    class HalfWay:
        name, supports_tools, config = "halfway", False, None

        def available(self):
            return True, ""

        def generate(self, messages, tools=None):
            yield Chunk(text="the first half")
            raise RuntimeError("died mid-stream")

    spare = _Works("a whole different answer")
    chain = FailoverProvider([HalfWay(), spare])

    got = ""
    with pytest.raises(RuntimeError, match="mid-stream"):
        for chunk in chain.generate([]):
            got += chunk.text

    assert got == "the first half"
    assert spare.calls == 0, "the reply would have been spliced"


def test_the_last_error_surfaces_when_everything_fails():
    import pytest

    from jarvis.llm.providers import FailoverProvider

    chain = FailoverProvider([_Fails("first down"), _Fails("last down")])
    with pytest.raises(RuntimeError, match="last down"):
        list(chain.generate([]))
    assert [name for name, _ in chain.attempts] == ["flaky", "flaky"]


def test_the_chain_always_ends_somewhere_local():
    """There must always be one more thing to try."""
    for keys in (frozenset(), frozenset({"gemini"}), frozenset({"anthropic"})):
        for task in (Task.VOICE, Task.CHAT, Task.DEEP, Task.CLASSIFY):
            chain = Router(available=keys).chain(task)
            assert chain, f"{task.value} with {keys} has no route at all"
            assert chain[-1].provider == "ollama", (
                f"{task.value} with {keys} ends at {chain[-1].provider}")


def test_each_task_waits_as_long_as_its_user_can_stand():
    """A hang costs what the task can afford, not one number for all.

    Measured: a hanging provider is given up on at exactly the configured
    read timeout (30.1s observed against a 30s setting, 5.0s against 5s),
    and failover then answers. So this number is the whole latency of a dead
    provider, and it has to differ by route — gemini-3.1-flash-lite answers
    a voice turn in 450-870ms with someone standing there, while
    gemini-helium took 40.7s to first token on a DEEP question it got right.
    """
    from jarvis.agent import (
        DEEP_READ_TIMEOUT_S,
        VOICE_READ_TIMEOUT_S,
        _read_timeout_for,
    )
    from jarvis.llm.providers import READ_TIMEOUT_S
    from jarvis.llm.router import Task

    def seconds(task):
        return _read_timeout_for(task) or READ_TIMEOUT_S

    # Someone is waiting: fail over fast.
    assert seconds(Task.VOICE) == VOICE_READ_TIMEOUT_S == 10.0
    assert seconds(Task.CLASSIFY) == VOICE_READ_TIMEOUT_S

    # Nobody is waiting, and a slow answer there is not a broken one.
    assert seconds(Task.DEEP) == DEEP_READ_TIMEOUT_S == 90.0

    # The ordering is the point, and the old flat 120s is gone.
    assert seconds(Task.VOICE) < seconds(Task.CHAT) < seconds(Task.DEEP)
    assert max(seconds(t) for t in Task) <= 90.0, "a route can still hang for 120s"

    # Voice must stay well above the measured worst case, or a working
    # provider gets abandoned mid-answer.
    assert seconds(Task.VOICE) > 0.87 * 5, "too tight for a slow but live turn"


def test_driving_the_gui_gets_the_model_that_can():
    """The fast model cannot drive the interface, so a click must not use it.

    Measured before this route existed: gemini-3.1-flash-lite proposed zero
    clicks in four attempts at a named desktop icon, calling gui.inspect_tree
    without its `app` argument every time and then correctly reporting that it
    could not see the target. The route is fixed for a whole turn, so the
    decision has to come from the user's words.
    """
    from jarvis.agent import wants_control
    from jarvis.llm.router import Task, _ANTHROPIC, _OPENAI_SHAPED, _GEMINI

    assert wants_control("click the Submit button")
    assert wants_control("scroll down")
    assert wants_control("drag it to the trash")

    # Words common enough in speech that upgrading on them would make every
    # ordinary turn wait for the slow model.
    assert not wants_control("what type of file is this?")
    assert not wants_control("press on regardless")
    # A report of what happened is not an instruction to do it.
    assert not wants_control("I clicked it yesterday")

    # Every provider table must answer for it, or the first GUI turn on a
    # non-Gemini provider is a KeyError instead of a click.
    for table in (_ANTHROPIC, _OPENAI_SHAPED, _GEMINI):
        assert Task.CONTROL in table


def test_a_gui_turn_waits_as_long_as_a_deep_one():
    """Driving the GUI is not latency-bound and must not use the voice budget."""
    from jarvis.agent import _read_timeout_for, DEEP_READ_TIMEOUT_S
    from jarvis.llm.router import Task

    assert _read_timeout_for(Task.CONTROL) == DEEP_READ_TIMEOUT_S
    assert _read_timeout_for(Task.VOICE) < DEEP_READ_TIMEOUT_S
