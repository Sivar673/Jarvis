"""The concrete providers: echo, ollama, groq, gemini, openrouter.

Groq and OpenRouter both speak the OpenAI chat-completions shape, so they
share an implementation and differ only in defaults. Gemini does not, and gets
its own. Ollama is its own thing and is the one that needs no key.

One rule throughout: **an API key never appears in an exception message.**
Errors from here travel back through the ingest chokepoint into the model's
own context, so a provider that quoted its request on failure would hand the
key to the component this whole system exists to contain.
"""

from __future__ import annotations

import json
from typing import Any, Iterator

import httpx

from jarvis.llm.base import (
    Chunk,
    LLMError,
    Message,
    Provider,
    ProviderConfig,
    ToolCall,
    key_from_env,
    register,
    tool_name_from_wire,
    tool_name_to_wire,
)

READ_TIMEOUT_S = 30.0
"""Default ceiling on silence from a provider that accepted the request.

Was 120s, which predates FailoverProvider: with nothing to fall back to,
waiting was all a turn could do. Now the chain always ends somewhere that
answers, so a long wait buys nothing — it spends the user's patience before
trying the thing that works. Measured: a 503 fails over in ~2s, a *hang*
took the full two minutes.

This is a hang detector, not a generation budget. httpx applies it to each
read, so an answer that keeps streaming never trips it.

Per-task overrides come from ProviderConfig.read_timeout; DEEP raises it,
because gemini-helium's 40.7s to first token was a real measurement on a
question it answered correctly, not a hang.
"""

TIMEOUT = httpx.Timeout(connect=5.0, read=READ_TIMEOUT_S, write=10.0, pool=5.0)


def _timeout(config) -> httpx.Timeout:
    """The shared timeout, or this config's own read ceiling."""
    seconds = getattr(config, "read_timeout", 0.0) or READ_TIMEOUT_S
    return httpx.Timeout(connect=5.0, read=seconds, write=10.0, pool=5.0)
"""Long read, short connect. Generation legitimately takes a minute on a local
7B model; a *connection* that takes more than five seconds means nothing is
listening and the wizard should say so rather than hang."""


@register("echo")
class EchoProvider(Provider):
    """No key, no network, no model. The default until one is configured.

    It is not a mock — it ships, and it is what makes a fresh clone runnable.
    It reflects the last user message plus a note about what it can see, which
    is enough to prove the tool loop, retrieval and permissions all work.
    """

    name = "echo"
    setup_hint = "Works immediately. Replace it with Ollama or a free API key for real answers."

    def generate(self, messages: list[Message],
                 tools: list[dict] | None = None) -> Iterator[Chunk]:
        last = next((m for m in reversed(messages) if m.role == "user"), None)
        context = [m for m in messages if m.role == "system"]
        text = (
            f"[echo provider] You said: {last.content if last else '(nothing)'}\n"
            f"I can see {len(context)} system message(s) and "
            f"{len(messages)} message(s) of history.\n"
            f"Configure Ollama or a free API key in Settings for real answers."
        )
        for word in text.split(" "):
            yield Chunk(word + " ")
        yield Chunk("", done=True)


class FailoverProvider(Provider):
    """Tries each provider in turn, but only before anything has been said.

    A key being present does not mean a model will answer: gemini-3.8-flash
    returns 503 "experiencing high demand" with a perfectly valid key, and
    before this the turn simply failed. The preference list in router.py
    already names who to try next; this is what actually tries them.

    ## Why it stops failing over once text has started

    Switching providers mid-reply would replay the answer from the top, so
    the user hears the first half of one answer followed by the whole of
    another. A failure after the first token is therefore raised, not
    recovered: a truncated reply is bad, a spliced one is incoherent.

    The last provider's error is the one that surfaces, because by then it
    is the only one left and its message is the actionable one.
    """

    name = "failover"
    needs_key = False

    def __init__(self, providers: list[Provider]):
        if not providers:
            raise ValueError("FailoverProvider needs at least one provider")
        self._providers = providers
        self.attempts: list[tuple[str, str]] = []
        """(provider name, error) for each one that failed, for reporting."""

    @property
    def supports_tools(self) -> bool:
        # The first provider's answer: tool syntax is decided when the
        # prompt is built, and a fallback cannot retroactively change it.
        return self._providers[0].supports_tools

    @property
    def config(self):
        """The head of the chain's config.

        Callers ask a provider what model it is using, and the honest answer
        for a chain is the one it will try first — the fallbacks exist
        precisely because they are not expected to be reached.
        """
        return self._providers[0].config

    def available(self) -> tuple[bool, str]:
        for provider in self._providers:
            ok, why = provider.available()
            if ok:
                return True, f"{provider.name}: {why}"
        return False, "no provider in the chain is available"

    def generate(self, messages, tools=None):
        self.attempts = []
        last = len(self._providers) - 1
        for index, provider in enumerate(self._providers):
            spoken = False
            try:
                for chunk in provider.generate(messages, tools):
                    spoken = spoken or bool(chunk.text)
                    yield chunk
                return
            except Exception as exc:                     # noqa: BLE001
                self.attempts.append((provider.name, str(exc)))
                if spoken or index == last:
                    # Mid-stream, or nothing left to try.
                    raise


@register("ollama")
class OllamaProvider(Provider):
    """A local model over HTTP. Free in the sense that matters most."""

    name = "ollama"
    supports_tools = True
    needs_key = False
    help_url = "https://ollama.com/download"
    setup_hint = ("Install Ollama, then run:  ollama pull llama3.2  "
                  "— no key, no quota, nothing leaves the machine.")

    @property
    def _base(self) -> str:
        return (self.config.base_url or "http://127.0.0.1:11434").rstrip("/")

    def available(self) -> tuple[bool, str]:
        try:
            response = httpx.get(f"{self._base}/api/tags", timeout=3.0)
            response.raise_for_status()
        except httpx.HTTPError:
            return False, ("no Ollama server on " + self._base +
                           " — install it from ollama.com and run `ollama serve`")
        models = [m.get("name", "") for m in response.json().get("models", [])]
        if not models:
            return False, "Ollama is running but has no models; run `ollama pull llama3.2`"
        if self.config.model and self.config.model not in models:
            return False, (f"model {self.config.model!r} is not pulled; "
                           f"available: {', '.join(models[:5])}")
        return True, f"{len(models)} model(s) available"

    def models(self) -> list[str]:
        try:
            response = httpx.get(f"{self._base}/api/tags", timeout=3.0)
            response.raise_for_status()
            return [m.get("name", "") for m in response.json().get("models", [])]
        except httpx.HTTPError:
            return []

    def generate(self, messages: list[Message],
                 tools: list[dict] | None = None) -> Iterator[Chunk]:
        payload: dict = {
            "model": self.config.model or "llama3.2",
            "messages": [m.to_wire() for m in messages],
            "stream": True,
            "options": {"temperature": self.config.temperature,
                        "num_predict": self.config.max_tokens},
        }
        if tools:
            payload["tools"] = [
                {"type": "function",
                 "function": {"name": tool_name_to_wire(t["name"]),
                              "description": t.get("description", ""),
                              "parameters": t.get("parameters")
                              or {"type": "object", "properties": {}}}}
                for t in tools
            ]
        try:
            with httpx.stream("POST", f"{self._base}/api/chat", json=payload,
                              timeout=_timeout(self.config)) as response:
                response.raise_for_status()
                for line in response.iter_lines():
                    if not line.strip():
                        continue
                    try:
                        frame = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    message = frame.get("message", {})
                    piece = message.get("content", "")
                    if piece:
                        yield Chunk(piece)
                    calls = []
                    for call in message.get("tool_calls") or []:
                        function = call.get("function", {})
                        arguments = function.get("arguments") or {}
                        if isinstance(arguments, str):
                            try:
                                arguments = json.loads(arguments)
                            except json.JSONDecodeError:
                                arguments = {}
                        calls.append(ToolCall(
                            name=tool_name_from_wire(str(function.get("name", ""))),
                            args=arguments if isinstance(arguments, dict) else {}))
                    if calls:
                        yield Chunk("", tool_calls=tuple(calls))
                    if frame.get("done"):
                        yield Chunk("", done=True)
                        return
        except httpx.HTTPError as exc:
            raise LLMError(f"Ollama request failed: {type(exc).__name__}",
                           provider=self.name) from None
        yield Chunk("", done=True)

    def embed(self, text: str) -> list[float]:
        """Used by the RAG index when embeddings are switched on."""
        model = self.config.extra.get("embed_model", "nomic-embed-text")
        try:
            response = httpx.post(f"{self._base}/api/embeddings",
                                  json={"model": model, "prompt": text},
                                  timeout=_timeout(self.config))
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise LLMError(f"Ollama embedding failed: {type(exc).__name__}",
                           provider=self.name) from None
        return list(response.json().get("embedding", []))


class _OpenAIShaped(Provider):
    """Groq and OpenRouter. Same wire format, different defaults."""

    env_names: tuple[str, ...] = ()
    default_model = ""
    default_base = ""
    needs_key = True
    supports_tools = True

    def _key(self) -> str:
        # Config first, env second — see key_from_env for why that order.
        return self.config.api_key or key_from_env(*self.env_names)

    def available(self) -> tuple[bool, str]:
        if not self._key():
            return False, f"no API key set (or ${self.env_names[0]})"
        return True, "key present"

    def generate(self, messages: list[Message],
                 tools: list[dict] | None = None) -> Iterator[Chunk]:
        key = self._key()
        if not key:
            raise LLMError(f"{self.name}: no API key configured",
                           provider=self.name)
        base = (self.config.base_url or self.default_base).rstrip("/")
        payload: dict = {
            "model": self.config.model or self.default_model,
            "messages": [m.to_wire() for m in messages],
            "stream": True,
            "temperature": self.config.temperature,
            "max_tokens": self.config.max_tokens,
        }
        if tools:
            payload["tools"] = [
                {"type": "function",
                 "function": {"name": tool_name_to_wire(t["name"]),
                              "description": t.get("description", ""),
                              "parameters": t.get("parameters")
                              or {"type": "object", "properties": {}}}}
                for t in tools
            ]
        pending: dict[int, dict[str, str]] = {}
        try:
            with httpx.stream("POST", f"{base}/chat/completions", json=payload,
                              headers={"Authorization": f"Bearer {key}"},
                              timeout=_timeout(self.config)) as response:
                if response.status_code >= 400:
                    response.read()
                    # Status only. The body can echo the request, key included.
                    raise LLMError(
                        f"{self.name} returned HTTP {response.status_code}",
                        provider=self.name)
                for line in response.iter_lines():
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        for call in _finish_calls(pending):
                            yield Chunk("", tool_calls=(call,))
                        yield Chunk("", done=True)
                        return
                    try:
                        frame = json.loads(data)
                    except json.JSONDecodeError:
                        continue
                    for choice in frame.get("choices", []):
                        delta = choice.get("delta", {})
                        piece = delta.get("content") or ""
                        if piece:
                            yield Chunk(piece)
                        # Streamed tool calls arrive in fragments keyed by
                        # index; accumulate rather than emitting each sliver.
                        for fragment in delta.get("tool_calls") or []:
                            slot = pending.setdefault(
                                fragment.get("index", 0), {"name": "", "args": ""})
                            function = fragment.get("function", {})
                            slot["name"] += function.get("name") or ""
                            slot["args"] += function.get("arguments") or ""
        except httpx.HTTPError as exc:
            raise LLMError(f"{self.name} request failed: {type(exc).__name__}",
                           provider=self.name) from None
        for call in _finish_calls(pending):
            yield Chunk("", tool_calls=(call,))
        yield Chunk("", done=True)


def _finish_calls(pending: dict[int, dict[str, str]]) -> list[ToolCall]:
    """Turn accumulated streamed fragments into calls."""
    out = []
    for slot in pending.values():
        if not slot["name"]:
            continue
        try:
            args = json.loads(slot["args"]) if slot["args"].strip() else {}
        except json.JSONDecodeError:
            args = {}
        out.append(ToolCall(name=tool_name_from_wire(slot["name"]),
                            args=args if isinstance(args, dict) else {}))
    return out


@register("groq")
class GroqProvider(_OpenAIShaped):
    name = "groq"
    env_names = ("GROQ_API_KEY",)
    default_model = "llama-3.3-70b-versatile"
    default_base = "https://api.groq.com/openai/v1"
    help_url = "https://console.groq.com/keys"
    setup_hint = "Free tier, no card. Sign in at console.groq.com and create a key."


@register("openrouter")
class OpenRouterProvider(_OpenAIShaped):
    name = "openrouter"
    env_names = ("OPENROUTER_API_KEY",)
    default_model = "meta-llama/llama-3.3-70b-instruct:free"
    default_base = "https://openrouter.ai/api/v1"
    help_url = "https://openrouter.ai/keys"
    setup_hint = "Free tier. Models with a `:free` suffix cost nothing."


@register("anthropic")
class AnthropicProvider(Provider):
    """Claude. Its own wire format, so its own class.

    Four things differ from the OpenAI shape enough to matter, and each one
    is a silent failure rather than a loud one if you get it wrong:

    - **The system prompt is a top-level field**, not a message with
      `role: "system"`. Sent as a message it is either rejected or quietly
      treated as the user talking, and Jarvis's entire tool contract and
      trust boundary live in that prompt.
    - **`max_tokens` is required.** There is no default to fall back on.
    - **Tool schemas use `input_schema`**, and tool names must match
      `^[a-zA-Z0-9_-]{1,64}$`, so the dots in `fs.read` have to go through
      the same wire-name mapping the OpenAI-shaped providers use.
    - **Streaming is typed events**, not one delta shape. Tool arguments
      arrive as `input_json_delta` fragments that have to be accumulated
      against the block index they belong to.

    Thinking is left unset on purpose. On current Claude models it is on by
    default and adaptive, and sending `{"type": "disabled"}` or a
    `budget_tokens` is rejected outright on the 5-series. Depth belongs to
    `output_config.effort`, which the router sets per task rather than this
    class hard-coding one answer for every kind of work.
    """

    name = "anthropic"
    needs_key = True
    supports_tools = True
    default_model = "claude-opus-5-5"
    default_base = "https://api.anthropic.com/v1"
    api_version = "2023-06-01"
    help_url = "https://console.anthropic.com/settings/keys"
    setup_hint = ("Paid, no free tier. Create a key at console.anthropic.com "
                  "— it is a different account from claude.ai.")

    def _key(self) -> str:
        return self.config.api_key or key_from_env("ANTHROPIC_API_KEY")

    def available(self) -> tuple[bool, str]:
        if not self._key():
            return False, "no API key set (or $ANTHROPIC_API_KEY)"
        return True, "key present"

    def generate(self, messages: list[Message],
                 tools: list[dict] | None = None) -> Iterator[Chunk]:
        key = self._key()
        if not key:
            raise LLMError("anthropic: no API key configured", provider=self.name)
        base = (self.config.base_url or self.default_base).rstrip("/")

        # Claude takes the system prompt beside the conversation, not inside
        # it. Several system messages are joined rather than dropped: losing
        # one silently would strip a rule the broker's behaviour depends on.
        system = "\n\n".join(m.content for m in messages if m.role == "system")
        turns = [m.to_wire() for m in messages if m.role != "system"]

        payload: dict = {
            "model": self.config.model or self.default_model,
            "messages": turns,
            "max_tokens": self.config.max_tokens,
            "stream": True,
        }
        if system:
            payload["system"] = system
        effort = (self.config.extra or {}).get("effort")
        if effort:
            # Depth per task, set by the router. Claude 5-series models
            # reject a thinking budget outright; effort is the control.
            payload["output_config"] = {"effort": effort}
        if tools:
            payload["tools"] = [
                {"name": tool_name_to_wire(t["name"]),
                 "description": t.get("description", ""),
                 "input_schema": (t.get("parameters")
                                  or {"type": "object", "properties": {}})}
                for t in tools
            ]

        pending: dict[int, dict[str, str]] = {}
        try:
            with httpx.stream("POST", f"{base}/messages", json=payload,
                              headers={"x-api-key": key,
                                       "anthropic-version": self.api_version},
                              timeout=_timeout(self.config)) as response:
                if response.status_code >= 400:
                    response.read()
                    # Status only: the body echoes the request, and the
                    # request carries the system prompt and the user's data.
                    raise LLMError(
                        f"anthropic returned HTTP {response.status_code}",
                        provider=self.name)
                for line in response.iter_lines():
                    if not line.startswith("data:"):
                        continue
                    try:
                        frame = json.loads(line[5:].strip())
                    except json.JSONDecodeError:
                        continue
                    kind = frame.get("type")

                    if kind == "content_block_start":
                        block = frame.get("content_block", {})
                        if block.get("type") == "tool_use":
                            pending[frame.get("index", 0)] = {
                                "name": block.get("name", ""), "args": ""}
                    elif kind == "content_block_delta":
                        delta = frame.get("delta", {})
                        if delta.get("type") == "text_delta":
                            piece = delta.get("text") or ""
                            if piece:
                                yield Chunk(piece)
                        elif delta.get("type") == "input_json_delta":
                            slot = pending.get(frame.get("index", 0))
                            if slot is not None:
                                slot["args"] += delta.get("partial_json") or ""
                    elif kind == "message_stop":
                        break
                    elif kind == "error":
                        raise LLMError(
                            "anthropic: "
                            f"{frame.get('error', {}).get('type', 'stream error')}",
                            provider=self.name)
        except httpx.HTTPError as exc:
            raise LLMError(f"anthropic request failed: {type(exc).__name__}",
                           provider=self.name) from None

        for call in _finish_calls(pending):
            yield Chunk("", tool_calls=(call,))
        yield Chunk("", done=True)


# Gemini's `parameters` is an OpenAPI 3.0 Schema, not JSON Schema, and its
# REST layer rejects a field it does not recognise with a 400 that takes the
# whole turn down rather than ignoring the field. Measured against the live
# API: `additionalProperties` and `$schema` are both fatal, while `title` and
# `pattern` are accepted.
#
# So this is an allowlist rather than a denylist of the two that were caught.
# A denylist would hold until some future tool spec adds `oneOf` or `$defs`,
# and then every tool would go down together — a tool schema is not sent
# alone. Dropping a constraint is the cheaper failure by a wide margin: the
# broker validates arguments when the call arrives, so a looser schema costs
# the model a hint, while an unknown keyword costs the user the turn.
_GEMINI_SCHEMA_KEYS = frozenset({
    "type", "format", "title", "description", "nullable", "enum", "items",
    "properties", "required", "propertyOrdering", "default", "example",
    "anyOf", "minimum", "maximum", "minItems", "maxItems", "minLength",
    "maxLength", "minProperties", "maxProperties", "pattern",
})


def _gemini_schema(schema: Any) -> Any:
    """Strip a JSON Schema to the subset Gemini's REST API will parse."""
    if not isinstance(schema, dict):
        return schema
    out: dict[str, Any] = {}
    for key, value in schema.items():
        if key not in _GEMINI_SCHEMA_KEYS:
            continue
        if key == "properties" and isinstance(value, dict):
            out[key] = {k: _gemini_schema(v) for k, v in value.items()}
        elif key == "items":
            out[key] = _gemini_schema(value)
        elif key == "anyOf" and isinstance(value, list):
            out[key] = [_gemini_schema(v) for v in value]
        else:
            out[key] = value
    return out


@register("gemini")
class GeminiProvider(Provider):
    """Google's free tier. Its own wire format, so its own class."""

    name = "gemini"
    needs_key = True
    supports_tools = True
    """Gemini has had native function calling all along; this class simply
    never declared it, so it inherited False from `Provider` and was handed
    all 46 tools as prompt text to answer in an invented text protocol.

    What that cost, measured on a desktop-icon click against Finder: the
    fast model proposed 0 usable calls in 4 runs and gemini-helium 2 in 7,
    with dropped arguments, malformed `gui` calls and one run that answered
    with pyautogui source instead of calling anything. The same probe
    against this path produced a correct `fs.list` call on the first try
    from the *fast* model."""

    help_url = "https://aistudio.google.com/apikey"
    setup_hint = "Free tier. Get a key from Google AI Studio."

    def _key(self) -> str:
        return self.config.api_key or key_from_env("GEMINI_API_KEY",
                                                   "GOOGLE_API_KEY")

    def available(self) -> tuple[bool, str]:
        if not self._key():
            return False, "no API key set (or $GEMINI_API_KEY)"
        return True, "key present"

    def generate(self, messages: list[Message],
                 tools: list[dict] | None = None) -> Iterator[Chunk]:
        key = self._key()
        if not key:
            raise LLMError("gemini: no API key configured", provider=self.name)
        model = self.config.model or "gemini-2.0-flash"
        base = (self.config.base_url
                or "https://generativelanguage.googleapis.com/v1beta").rstrip("/")

        # Gemini keeps the system prompt outside the turn list.
        system = "\n\n".join(m.content for m in messages if m.role == "system")
        contents = [
            {"role": "model" if m.role == "assistant" else "user",
             "parts": [{"text": m.content}]}
            for m in messages if m.role != "system"
        ]
        payload: dict = {
            "contents": contents,
            "generationConfig": {"temperature": self.config.temperature,
                                 "maxOutputTokens": self.config.max_tokens},
        }
        if system:
            payload["systemInstruction"] = {"parts": [{"text": system}]}
        if tools:
            payload["tools"] = [{"functionDeclarations": [
                {"name": tool_name_to_wire(t["name"]),
                 "description": t.get("description", ""),
                 "parameters": _gemini_schema(
                     t.get("parameters")
                     or {"type": "object", "properties": {}})}
                for t in tools
            ]}]

        url = f"{base}/models/{model}:streamGenerateContent?alt=sse"
        try:
            with httpx.stream("POST", url, json=payload,
                              headers={"x-goog-api-key": key},
                              timeout=_timeout(self.config)) as response:
                if response.status_code >= 400:
                    response.read()
                    # The body, not just the code. Google explains exactly
                    # which model or field it objected to, and discarding
                    # that turned a one-line diagnosis ("model X is not
                    # found for API version v1beta") into a bare 404 that
                    # looked like an authentication problem. The key and
                    # the URL are never included — only the explanation.
                    detail = ""
                    try:
                        body = response.json()
                        detail = (body.get("error", {}).get("message", "")
                                  if isinstance(body, dict) else "")
                    except Exception:  # noqa: BLE001 - body may not be JSON
                        detail = response.text[:300]
                    raise LLMError(
                        f"gemini returned HTTP {response.status_code}"
                        + (f": {detail}" if detail else "")
                        + f" (model {model!r})",
                        provider=self.name)
                for line in response.iter_lines():
                    if not line.startswith("data:"):
                        continue
                    try:
                        frame = json.loads(line[5:].strip())
                    except json.JSONDecodeError:
                        continue
                    for candidate in frame.get("candidates", []):
                        for part in candidate.get("content", {}).get("parts", []):
                            # A part carries one or the other, but checking
                            # both independently costs nothing and means a
                            # part that carried both would not lose half.
                            call = part.get("functionCall") or {}
                            if call.get("name"):
                                args = call.get("args")
                                yield Chunk("", tool_calls=(ToolCall(
                                    name=tool_name_from_wire(call["name"]),
                                    args=args if isinstance(args, dict) else {},
                                ),))
                            if part.get("text"):
                                yield Chunk(part["text"])
        except httpx.HTTPError as exc:
            raise LLMError(f"gemini request failed: {type(exc).__name__}",
                           provider=self.name) from None
        yield Chunk("", done=True)
