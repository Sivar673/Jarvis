"""The task scheduler, and the thing it deliberately cannot do.

The interesting assertion in this file is not that tasks fire on time. It is
that a scheduled task runs with `user_present=False`, which means the trust
boundary treats it exactly as it treats any other unattended turn: no
standing grant applies, no confirm-tier action proceeds, and the attendance
latch destroys any grant that was live. The scheduler stores a *goal*, never
a capability.
"""

from __future__ import annotations

import time

import pytest

from jarvis.broker import Broker, ToolRequest
from jarvis.config import PolicyConfig, ToolRule
from jarvis.device import host
from jarvis.errors import ApprovalRequired
from jarvis.provenance import TurnContext
from jarvis.scheduler import MAX_TASKS, MIN_INTERVAL_SECONDS, Scheduler
from jarvis.tiers import Origin, Tier


@pytest.fixture
def scheduler(tmp_path):
    return Scheduler(tmp_path / "tasks.db")


# -- the boundary -----------------------------------------------------------


def test_a_scheduled_turn_cannot_perform_a_confirm_tier_action(tmp_path):
    """The whole safety story in one test. A background turn has no user, so
    `requires_fresh_approval` is True and no standing grant is visible —
    which is why the scheduler can store a goal without storing authority."""
    root = (tmp_path / "work").resolve()
    root.mkdir(parents=True)
    config = PolicyConfig(
        roots=[root],
        tool_rules=[ToolRule(tool="fs.write", tier=Tier.CONFIRM),
                    ToolRule(tool="fs.read", tier=Tier.AUTO)],
        audit_path=tmp_path / "audit.jsonl",
        killswitch_path=tmp_path / "HALTED",
        queue_path=tmp_path / "queue.jsonl",
        memory_path=root / "memory.jsonl")
    broker = Broker(config)

    # A grant made while the user was there...
    attended = TurnContext(user_present=True, device=host())
    broker.standing.attach(attended)
    broker.standing.add("fs.write", reason="session writes",
                        path_prefix=root, device=host())

    # ...is not available to the scheduled turn that follows.
    background = TurnContext(user_present=False, device=host())
    request = ToolRequest(
        tool="fs.write", args={"path": str(root / "x.txt"), "content": "x"},
        origin=Origin.INFERRED, path_args=("path",), writes=True)
    with pytest.raises(ApprovalRequired):
        broker.authorize(request, background)
    assert not (root / "x.txt").exists()


def test_a_scheduled_turn_may_still_read(tmp_path):
    """Positive control: if background work could do nothing at all, the
    scheduler would be decoration."""
    root = (tmp_path / "work").resolve()
    root.mkdir(parents=True)
    (root / "notes.md").write_text("content")
    config = PolicyConfig(
        roots=[root], tool_rules=[ToolRule(tool="fs.read", tier=Tier.AUTO)],
        audit_path=tmp_path / "audit.jsonl",
        killswitch_path=tmp_path / "HALTED",
        queue_path=tmp_path / "queue.jsonl",
        memory_path=root / "memory.jsonl")
    broker = Broker(config)
    grant = broker.authorize(
        ToolRequest(tool="fs.read", args={"path": str(root / "notes.md")},
                    origin=Origin.INFERRED, path_args=("path",)),
        TurnContext(user_present=False, device=host()))
    assert grant.via == "auto"


# -- storage ----------------------------------------------------------------


def test_a_task_round_trips(scheduler):
    task = scheduler.create("summarise my notes", delay_seconds=30)
    stored = scheduler.get(task.task_id)
    assert stored is not None
    assert stored.goal == "summarise my notes"
    assert not stored.recurring and stored.enabled


def test_due_returns_only_what_is_ready(scheduler):
    soon = scheduler.create("now", delay_seconds=0)
    scheduler.create("later", delay_seconds=3600)
    due = scheduler.due()
    assert [t.task_id for t in due] == [soon.task_id]


def test_a_disabled_task_is_never_due(scheduler):
    task = scheduler.create("paused", delay_seconds=0)
    scheduler.set_enabled(task.task_id, False)
    assert scheduler.due() == []


def test_a_one_shot_task_retires_after_running(scheduler):
    task = scheduler.create("once", delay_seconds=0)
    scheduler.record_run(task.task_id, "done")
    after = scheduler.get(task.task_id)
    assert after.runs == 1 and not after.enabled
    assert scheduler.due() == []


def test_a_recurring_task_reschedules_from_now(scheduler):
    """Not from its previous scheduled time. Catch-up semantics would fire a
    task missed overnight a dozen times the moment the machine wakes."""
    task = scheduler.create("hourly", delay_seconds=0,
                            interval_seconds=3600)
    before = time.time()
    scheduler.record_run(task.task_id, "ok")
    after = scheduler.get(task.task_id)
    assert after.enabled and after.runs == 1
    assert before + 3590 < after.next_run < before + 3610


def test_cancelling_removes_it(scheduler):
    task = scheduler.create("doomed", delay_seconds=0)
    assert scheduler.cancel(task.task_id)
    assert scheduler.get(task.task_id) is None
    assert not scheduler.cancel(task.task_id)


def test_tasks_survive_a_new_scheduler_object(scheduler, tmp_path):
    scheduler.create("persistent", delay_seconds=0)
    assert len(Scheduler(tmp_path / "tasks.db").list()) == 1


# -- the limits -------------------------------------------------------------


def test_a_too_frequent_recurrence_is_refused(scheduler):
    with pytest.raises(ValueError) as raised:
        scheduler.create("spam", interval_seconds=1)
    assert "shortest recurrence" in str(raised.value)
    scheduler.create("fine", interval_seconds=MIN_INTERVAL_SECONDS)


def test_an_empty_goal_is_refused(scheduler):
    for goal in ("", "   ", "\n"):
        with pytest.raises(ValueError):
            scheduler.create(goal)


def test_the_task_count_is_bounded(scheduler):
    for index in range(MAX_TASKS):
        scheduler.create(f"task {index}", delay_seconds=3600)
    with pytest.raises(ValueError) as raised:
        scheduler.create("one too many")
    assert str(MAX_TASKS) in str(raised.value)


def test_stats_report_what_is_pending(scheduler):
    scheduler.create("a", delay_seconds=60)
    task = scheduler.create("b", delay_seconds=120)
    scheduler.set_enabled(task.task_id, False)
    stats = scheduler.stats()
    assert stats["tasks"] == 2 and stats["enabled"] == 1
