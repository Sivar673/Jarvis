"""The provider interface, and the registry that builds one from config.

Deliberately small. A provider turns messages into streamed text and reports
what it is; everything else — retrieval, tools, permissions — lives outside, so
swapping Llama for Gemini changes one config line and nothing else.

## Streaming is the interface, not an option

`generate` yields chunks. A blocking call that returns a whole string would be
simpler, and it would make the voice pipeline's overlap impossible: that
pipeline starts speaking the first sentence while the rest is still being
generated, and it cannot do that against a function that returns at the end.
Providers that have no streaming endpoint fake it by yielding once, so the
caller never has two code paths.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator

from jarvis.errors import JarvisError


class LLMError(JarvisError):
    """A provider failed. Carries the provider name so the UI can say which."""

    def __init__(self, message: str, *, provider: str = ""):
        super().__init__(message)
        self.provider = provider


@dataclass(frozen=True)
class Message:
    role: str
    """system, user, or assistant."""

    content: str

    def to_wire(self) -> dict[str, str]:
        return {"role": self.role, "content": self.content}


@dataclass(frozen=True)
class ToolCall:
    """A tool the model asked for, however it asked.

    Normalised here so the agent does not care whether it arrived as a
    native function call or as text it had to parse."""

    name: str
    args: dict[str, Any]


@dataclass(frozen=True)
class Chunk:
    """One streamed fragment."""

    text: str
    done: bool = False
    tool_calls: tuple["ToolCall", ...] = ()
    """Non-empty only from a provider using native function calling."""


def tool_name_to_wire(name: str) -> str:
    """`fs.list` -> `fs_list`.

    OpenAI-shaped APIs validate function names against
    `^[a-zA-Z0-9_-]{1,64}$`, which a dotted name fails. Ollama accepts dots,
    but one spelling across providers is cheaper than two code paths."""
    return name.replace(".", "_")


def tool_name_from_wire(name: str) -> str:
    return name.replace("_", ".", 1)


@dataclass(frozen=True)
class ProviderConfig:
    name: str
    model: str = ""
    api_key: str = ""
    """Never written to the audit log, never echoed in an error. Held in
    memory and in the config file, which is 0600 and selfprotect-secret."""

    base_url: str = ""
    temperature: float = 0.7
    max_tokens: int = 2048

    read_timeout: float = 0.0
    """Seconds to wait for the next chunk; 0 means the provider default.

    This is a hang detector, not a generation budget: httpx applies it to
    each read, so a long answer that keeps streaming never trips it. What
    it bounds is a provider that accepts the request and then says nothing.

    It has to be per-task because the honest values differ by an order of
    magnitude. A voice turn has someone waiting, and 120s of silence is
    indistinguishable from a crash. A DEEP turn does not: gemini-helium
    measured 40.7s to first token on a question it answered correctly, so
    a short ceiling there would fail over a provider that was working.
    """
    extra: dict[str, Any] = field(default_factory=dict)

    def redacted(self) -> dict[str, Any]:
        """For logs and the UI. The key becomes a presence flag, not a value."""
        return {"name": self.name, "model": self.model,
                "base_url": self.base_url, "has_api_key": bool(self.api_key),
                "temperature": self.temperature, "max_tokens": self.max_tokens,
                "read_timeout": self.read_timeout}


class Provider:
    """Base class. Subclasses implement `generate` and `available`."""

    name = "base"
    supports_tools = False
    """True when the provider has native function calling.

    Phase 1 used a text protocol everywhere, on the reasoning that native
    support was inconsistent across free models. Running llama3.2 showed that
    reasoning was backwards: a 3B model ignores a described format and invents
    its own (`<fs.list path="...">`), while the *same* model follows a native
    tool schema reliably. Inconsistent support is an argument for a fallback,
    not for refusing the good path. See DECISIONS.md D6."""

    needs_key = False
    """True for hosted providers. Drives what the onboarding wizard asks for."""

    help_url = ""
    setup_hint = ""

    def __init__(self, config: ProviderConfig):
        self.config = config

    def generate(self, messages: list[Message],
                 tools: list[dict[str, Any]] | None = None) -> Iterator[Chunk]:
        """Stream a reply. `tools` is ignored unless `supports_tools`."""
        raise NotImplementedError

    def available(self) -> tuple[bool, str]:
        """(ready, why not). Called by the wizard to show a live status dot."""
        return True, ""

    def complete(self, messages: list[Message],
                 tools: list[dict[str, Any]] | None = None) -> str:
        """Collect a stream into a string. For tests and non-streaming callers."""
        return "".join(chunk.text for chunk in self.generate(messages, tools))


_REGISTRY: dict[str, Callable[[ProviderConfig], Provider]] = {}


def register(name: str) -> Callable[[type[Provider]], type[Provider]]:
    def decorate(cls: type[Provider]) -> type[Provider]:
        _REGISTRY[name] = cls
        return cls

    return decorate


def known_providers() -> list[str]:
    return sorted(_REGISTRY)


def build_provider(config: ProviderConfig) -> Provider:
    factory = _REGISTRY.get(config.name)
    if factory is None:
        raise LLMError(
            f"unknown provider {config.name!r}; known: {', '.join(known_providers())}",
            provider=config.name)
    return factory(config)


def key_from_env(*names: str) -> str:
    """Read a key from the environment, first match wins.

    Env is checked *after* the config file rather than before, so a key the
    user typed into the wizard is not silently overridden by a stale shell
    export — the surprising direction of that precedence is the one that costs
    an afternoon.
    """
    for name in names:
        value = os.environ.get(name, "").strip()
        if value:
            return value
    return ""
