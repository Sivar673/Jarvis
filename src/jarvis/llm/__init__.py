"""LLM providers. One interface, several free backends.

The brief asks for free LLMs working out of the box. "Free" splits two ways
and both are supported:

    local       Ollama on this machine. No key, no network, no quota. The
                best answer when it is installed.
    free tier   Groq, Gemini, OpenRouter. A key, a quota, and a network hop,
                but nothing to download.

`echo` is the third thing and it is not a toy: it makes the pipeline runnable
before any of the above is configured, so the tool surface, retrieval,
permissions and UI can all be exercised end to end on a fresh clone. The smoke
tests run against it, which is why they need neither a key nor a network.
"""

from jarvis.llm.base import (
    Chunk,
    LLMError,
    Message,
    Provider,
    ProviderConfig,
    build_provider,
    known_providers,
    register,
)

# Imported for its side effect: the @register decorators populate the registry.
# Without this line `build_provider("echo")` raises "unknown provider" and the
# registry is empty, which is exactly what happened the first time.
from jarvis.llm import providers as _providers  # noqa: E402,F401

__all__ = ["Chunk", "LLMError", "Message", "Provider", "ProviderConfig",
           "build_provider", "known_providers", "register"]
