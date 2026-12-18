"""Per-platform implementations behind one interface.

Everything that cannot be written once lives here: launching an application,
listing windows, reading an accessibility tree, injecting input. The tool
servers import `current()` and never branch on `sys.platform` themselves, so
there is exactly one place that knows which OS this is and exactly one place
to look when a platform behaves differently.

The adapter is deliberately *not* a permission boundary. It performs; it does
not decide. Every call into it has already been through the broker, and an
adapter that started refusing things would be a second policy with none of
the audit.
"""

from __future__ import annotations

import sys

from jarvis.osadapter.base import OSAdapter, Unsupported

_CURRENT: OSAdapter | None = None


def current() -> OSAdapter:
    """The adapter for this machine. Built once, reused."""
    global _CURRENT
    if _CURRENT is None:
        if sys.platform == "darwin":
            from jarvis.osadapter.macos import MacAdapter

            _CURRENT = MacAdapter()
        elif sys.platform.startswith("win"):
            from jarvis.osadapter.windows import WindowsAdapter

            _CURRENT = WindowsAdapter()
        else:
            from jarvis.osadapter.base import OSAdapter as Fallback

            # Linux is not a target yet. The base class raises `Unsupported`
            # for everything, which gives a tool a clear refusal naming the
            # platform rather than an AttributeError from somewhere deeper.
            _CURRENT = Fallback()
    return _CURRENT


def reset() -> None:
    """Drop the cached adapter. For tests that substitute one."""
    global _CURRENT
    _CURRENT = None


__all__ = ["OSAdapter", "Unsupported", "current", "reset"]
