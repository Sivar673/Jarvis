"""Jarvis capability layer.

Phase 1 is the permission core. No tool in this package can execute anything;
the executors in Phase 2 take a Grant, and Broker.authorize is the only source
of Grants.
"""

from jarvis.approval import ApprovalPrompt, Approver
from jarvis.audit import AuditLog
from jarvis.broker import Broker, Grant, ToolRequest
from jarvis.config import PolicyConfig, load
from jarvis.errors import ApprovalRequired, ConfigError, Denied, KillSwitchEngaged
from jarvis.killswitch import KillSwitch
from jarvis.provenance import Channel, TaintSource, Trust, TurnContext
from jarvis.queue import ActionQueue, QueuedAction
from jarvis.tiers import Origin, Tier

__all__ = [
    "ApprovalPrompt", "ApprovalRequired", "Approver", "AuditLog", "ActionQueue",
    "Broker", "Channel", "ConfigError", "Denied", "Grant", "KillSwitch",
    "KillSwitchEngaged", "Origin", "PolicyConfig", "QueuedAction", "TaintSource",
    "Tier", "ToolRequest", "Trust", "TurnContext", "load",
]
