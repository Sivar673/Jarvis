"""Every refusal path in the permission layer raises one of these.

Denials are exceptions rather than return values so that a caller cannot
accidentally proceed by ignoring a result.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from jarvis.approval import ApprovalPrompt


class JarvisError(Exception):
    pass


class ConfigError(JarvisError):
    """policy.toml is missing, malformed, or internally inconsistent."""


class Denied(JarvisError):
    """The request was refused. Carries the reason for the audit log."""

    def __init__(self, reason: str, *, rule: str | None = None):
        super().__init__(reason)
        self.reason = reason
        self.rule = rule


class ApprovalRequired(JarvisError):
    """A confirm-tier call reached the broker without an approval token.

    This is not a failure — it is the signal to go ask the user. It carries
    the prompt that must be shown before an approval token can be minted.
    """

    def __init__(self, prompt: "ApprovalPrompt"):
        super().__init__(prompt.summary)
        self.prompt = prompt


class KillSwitchEngaged(JarvisError):
    """All tool access is revoked. Nothing executes until it is cleared."""
