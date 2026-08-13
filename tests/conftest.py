from __future__ import annotations

import pytest

from jarvis.approval import Approver
from jarvis.audit import AuditLog
from jarvis.broker import Broker
from jarvis.config import PolicyConfig, ToolRule
from jarvis.device import host
from jarvis.killswitch import KillSwitch
from jarvis.provenance import TurnContext
from jarvis.tiers import Tier


class RecordingApprover(Approver):
    """Test double. Records prompts; never auto-approves."""

    def __init__(self, answer: bool = False):
        self.answer = answer
        self.prompts = []

    def ask(self, prompt):
        self.prompts.append(prompt)
        return self.answer


@pytest.fixture
def workspace(tmp_path):
    root = tmp_path / "project"
    (root / "src").mkdir(parents=True)
    (root / "src" / "main.py").write_text("print('hi')\n")
    (root / ".env").write_text("API_KEY=sk-live-should-never-be-read\n")
    (root / "notes.md").write_text("notes\n")

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("not yours\n")

    readonly = tmp_path / "reference"
    readonly.mkdir()
    (readonly / "spec.md").write_text("spec\n")

    return {"root": root, "outside": outside, "readonly": readonly, "tmp": tmp_path}


@pytest.fixture
def config(workspace, tmp_path):
    return PolicyConfig(
        roots=[workspace["root"].resolve()],
        read_only_roots=[workspace["readonly"].resolve()],
        tool_rules=[
            ToolRule(tool="fs.read", tier=Tier.AUTO),
            ToolRule(tool="fs.write", tier=Tier.CONFIRM),
            ToolRule(tool="fs.delete", tier=Tier.CONFIRM),
            ToolRule(tool="shell.run", tier=Tier.CONFIRM),
            ToolRule(tool="shell.run", tier=Tier.NEVER, when={"command": "curl"}),
            ToolRule(tool="mail.send", tier=Tier.CONFIRM),
            ToolRule(tool="creds.read", tier=Tier.NEVER),
        ],
        default_tier=Tier.NEVER,
        audit_path=tmp_path / "audit.jsonl",
        killswitch_path=tmp_path / "HALTED",
        queue_path=tmp_path / "queue.jsonl",
        # Inside the root on purpose, which is also where it sits in the real
        # deployment (~/Jarvis is a declared root). Putting it outside would
        # make the self-protection tests pass on containment instead — the
        # secret check would never be the reason. Left at its default it
        # writes into the real ~/Jarvis, which is how the first Phase 4 test
        # run put a file in the working tree.
        memory_path=workspace["root"] / "memory.jsonl",
    )


@pytest.fixture
def approver():
    return RecordingApprover()


@pytest.fixture
def broker(config, approver):
    return Broker(
        config,
        audit=AuditLog(config.audit_path),
        killswitch=KillSwitch(config.killswitch_path),
    )


@pytest.fixture
def turn():
    # `device` is not optional in practice. A TurnContext with no device holds
    # no standing grants by design (see device.py), so a fixture without one
    # would quietly turn every standing-grant test into a test of the
    # unknown-device refusal.
    return TurnContext(user_present=True, device=host())
