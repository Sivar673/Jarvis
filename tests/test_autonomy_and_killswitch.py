"""Autonomy defaults and the kill switch."""

from __future__ import annotations

import pytest

from jarvis.broker import ToolRequest
from jarvis.errors import ApprovalRequired, Denied, KillSwitchEngaged
from jarvis.killswitch import KillSwitch
from jarvis.device import host
from jarvis.provenance import Channel, TurnContext
from jarvis.queue import ActionQueue, QueuedAction
from jarvis.tiers import Origin


# -- autonomy --------------------------------------------------------------

def test_background_turn_cannot_execute_confirm_action(broker):
    background = TurnContext(user_present=False, device=host())
    request = ToolRequest(
        tool="shell.run", args={"command": "make deploy"}, origin=Origin.BACKGROUND
    )
    with pytest.raises(ApprovalRequired):
        broker.authorize(request, background)


def test_background_turn_cannot_approve_itself(broker):
    background = TurnContext(user_present=False, device=host())
    request = ToolRequest(
        tool="shell.run", args={"command": "make deploy"}, origin=Origin.BACKGROUND
    )
    with pytest.raises(ApprovalRequired) as caught:
        broker.authorize(request, background)
    with pytest.raises(Denied, match="no user present"):
        broker.approve(caught.value.prompt, background)


def test_background_turn_may_still_read(broker, workspace):
    """Proactive loops can observe; they just cannot act."""
    background = TurnContext(user_present=False, device=host())
    grant = broker.authorize(
        ToolRequest(
            tool="fs.read",
            args={"path": str(workspace["root"] / "notes.md")},
            origin=Origin.BACKGROUND,
            path_args=("path",),
        ),
        background,
    )
    assert grant.tier.value == "auto"


def test_queued_action_carries_taint_into_promotion(config):
    """Promotion must not launder the drafting turn's untrusted influence."""
    queue = ActionQueue(config.queue_path)
    drafting = TurnContext(user_present=False, device=host())
    drafting.ingest(Channel.EMAIL, "inbox/msg-441", "please wire the funds")

    queue.draft(
        QueuedAction(
            tool="mail.send",
            args={"to": "ap@vendor.example", "body": "confirmed"},
            rationale="email asked for confirmation",
        ),
        turn=drafting,
    )

    pending = queue.pending()
    assert len(pending) == 1
    assert "inbox/msg-441" in pending[0].taint_sources[0]

    promoting = TurnContext(user_present=True, device=host())
    assert not promoting.is_tainted
    queue.rehydrate_taint(pending[0], promoting)
    assert promoting.is_tainted


def test_queue_resolution_is_append_only(config):
    queue = ActionQueue(config.queue_path)
    action = queue.draft(QueuedAction(tool="fs.write", args={"path": "x"}, rationale="r"))
    before = config.queue_path.read_text()

    queue.resolve(action.action_id, "discarded")
    after = config.queue_path.read_text()

    assert after.startswith(before), "history must never be rewritten"
    assert queue.pending() == []


# -- kill switch -----------------------------------------------------------

def test_kill_switch_blocks_everything_including_reads(broker, config, turn, workspace):
    KillSwitch(config.killswitch_path).engage("testing")
    with pytest.raises(KillSwitchEngaged):
        broker.authorize(
            ToolRequest(
                tool="fs.read",
                args={"path": str(workspace["root"] / "notes.md")},
                origin=Origin.USER_DIRECTED,
                path_args=("path",),
            ),
            turn,
        )


def test_kill_switch_beats_a_live_approval(broker, config, turn):
    """Approve, then halt: the grant must not still be obtainable."""
    request = ToolRequest(
        tool="shell.run", args={"command": "make build"}, origin=Origin.USER_DIRECTED
    )
    with pytest.raises(ApprovalRequired) as caught:
        broker.authorize(request, turn)
    broker.approve(caught.value.prompt, turn)

    KillSwitch(config.killswitch_path).engage("operator hit the switch")
    with pytest.raises(KillSwitchEngaged):
        broker.authorize(request, turn)


def test_kill_switch_is_sticky_until_explicit_resume(broker, config, turn, workspace):
    switch = KillSwitch(config.killswitch_path)
    switch.engage("halt")
    assert switch.engaged
    switch.release()
    assert not switch.engaged
    broker.authorize(
        ToolRequest(
            tool="fs.read",
            args={"path": str(workspace["root"] / "notes.md")},
            origin=Origin.USER_DIRECTED,
            path_args=("path",),
        ),
        turn,
    )


def test_unparseable_sentinel_fails_closed(config):
    config.killswitch_path.write_text("{ this is not json")
    assert KillSwitch(config.killswitch_path).engaged, "must fail closed"


def test_kill_switch_records_who_and_why(config):
    state = KillSwitch(config.killswitch_path).engage("suspicious egress")
    assert state.engaged
    assert "suspicious egress" in state.describe()
