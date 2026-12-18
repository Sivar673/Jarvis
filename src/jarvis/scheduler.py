"""Delayed and recurring work, in SQLite.

The brief wants Jarvis to run workflows in the background. That is a larger
change than it looks, because the whole permission model is built on a human
being present: `TurnContext.user_present` is False for background work,
`requires_fresh_approval` returns True whenever it is, and standing grants
are destroyed the moment the attendance latch sees an unattended turn.

None of that is loosened here. A scheduled task therefore **cannot perform a
confirm-tier action**. What it can do is run auto-tier tools — reads,
listings, searches, system info — and *queue* anything else for the user to
approve when they are next at the keyboard. That is the same posture Phase 2
chose for proactive work, and it is the reason this module stores a task
rather than a capability: the row says what to attempt, never what is
allowed.

## Why SQLite and not a JSONL log

Everything else durable in this project is an append-only JSONL file, because
it is greppable and because tamper-evidence matters for it. Neither applies
here. A schedule is mutable by nature — a recurring task updates its next-run
time on every tick — and rewriting a log file to change one row is how you
lose the other rows. SQLite gives atomic updates and a real index on
`next_run`, which is the only query this ever makes.

The tasks table is not an audit trail. Every *execution* still goes through
the broker and lands in the hash-chained log like anything else.
"""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

MAX_TASKS = 200
MIN_INTERVAL_SECONDS = 60.0
"""The shortest recurrence allowed.

Not a performance limit — a blast-radius one. A task repeating every second
is a task that has run 86,400 times before anyone notices it is wrong, and
every one of those runs is a real tool call against a real machine."""


@dataclass(frozen=True)
class Task:
    task_id: str
    goal: str
    """What to ask the assistant to do, in the user's own words."""

    next_run: float
    interval_seconds: float = 0.0
    """0 means run once and retire."""

    created_at: float = 0.0
    created_by_device: str = ""
    last_run: float | None = None
    last_result: str = ""
    runs: int = 0
    enabled: bool = True

    @property
    def recurring(self) -> bool:
        return self.interval_seconds > 0

    def describe(self) -> str:
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(self.next_run))
        cadence = (f"every {self.interval_seconds / 60:.0f}m"
                   if self.recurring else "once")
        state = "" if self.enabled else " [disabled]"
        return f"[{self.task_id}] {when} {cadence}{state} — {self.goal}"

    def to_wire(self) -> dict[str, Any]:
        return {"task_id": self.task_id, "goal": self.goal,
                "next_run": self.next_run, "interval_seconds": self.interval_seconds,
                "recurring": self.recurring, "runs": self.runs,
                "last_run": self.last_run, "last_result": self.last_result[:400],
                "enabled": self.enabled, "describe": self.describe()}


class Scheduler:
    """Stores tasks and says which are due. It does not run anything.

    Deliberately: running a task means building a turn, and a turn needs a
    device, a provenance recorder and a broker. Handing all of that to the
    store would make it the second place that can start work. The host asks
    `due()` and drives the agent itself.
    """

    def __init__(self, path: Path):
        self.path = Path(path).expanduser()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._connect().close()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=10.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("""
            CREATE TABLE IF NOT EXISTS tasks (
                task_id TEXT PRIMARY KEY,
                goal TEXT NOT NULL,
                next_run REAL NOT NULL,
                interval_seconds REAL NOT NULL DEFAULT 0,
                created_at REAL NOT NULL,
                created_by_device TEXT NOT NULL DEFAULT '',
                last_run REAL,
                last_result TEXT NOT NULL DEFAULT '',
                runs INTEGER NOT NULL DEFAULT 0,
                enabled INTEGER NOT NULL DEFAULT 1
            )""")
        connection.execute(
            "CREATE INDEX IF NOT EXISTS tasks_due ON tasks(enabled, next_run)")
        connection.commit()
        return connection

    # -- writing ---------------------------------------------------------

    def create(self, goal: str, *, delay_seconds: float = 0.0,
               interval_seconds: float = 0.0, device: str = "") -> Task:
        goal = goal.strip()
        if not goal:
            raise ValueError("a task needs a goal")
        if len(goal) > 2000:
            raise ValueError("goal is too long; say it in under 2000 characters")
        if interval_seconds and interval_seconds < MIN_INTERVAL_SECONDS:
            raise ValueError(
                f"the shortest recurrence is {MIN_INTERVAL_SECONDS:.0f}s; a task "
                f"repeating faster than that runs thousands of times before "
                f"anyone notices it is wrong")

        with self._connect() as connection:
            count = connection.execute(
                "SELECT COUNT(*) FROM tasks WHERE enabled = 1").fetchone()[0]
            if count >= MAX_TASKS:
                raise ValueError(f"already at {MAX_TASKS} enabled tasks")
            task = Task(
                task_id=f"task-{uuid.uuid4().hex[:8]}", goal=goal,
                next_run=time.time() + max(0.0, delay_seconds),
                interval_seconds=interval_seconds, created_at=time.time(),
                created_by_device=device,
            )
            connection.execute(
                "INSERT INTO tasks (task_id, goal, next_run, interval_seconds, "
                "created_at, created_by_device) VALUES (?,?,?,?,?,?)",
                (task.task_id, task.goal, task.next_run, task.interval_seconds,
                 task.created_at, task.created_by_device))
        return task

    def cancel(self, task_id: str) -> bool:
        with self._connect() as connection:
            cursor = connection.execute("DELETE FROM tasks WHERE task_id = ?",
                                        (task_id,))
            return cursor.rowcount > 0

    def set_enabled(self, task_id: str, enabled: bool) -> bool:
        with self._connect() as connection:
            cursor = connection.execute(
                "UPDATE tasks SET enabled = ? WHERE task_id = ?",
                (1 if enabled else 0, task_id))
            return cursor.rowcount > 0

    def record_run(self, task_id: str, result: str) -> None:
        """Mark a task run and schedule the next one, or retire it.

        The next run is computed from *now* rather than from the previous
        scheduled time. Catch-up semantics would fire a task that was missed
        for six hours twelve times in a row the moment the machine wakes.
        """
        with self._connect() as connection:
            row = connection.execute(
                "SELECT interval_seconds FROM tasks WHERE task_id = ?",
                (task_id,)).fetchone()
            if row is None:
                return
            interval = float(row["interval_seconds"])
            if interval > 0:
                connection.execute(
                    "UPDATE tasks SET last_run = ?, last_result = ?, "
                    "runs = runs + 1, next_run = ? WHERE task_id = ?",
                    (time.time(), result[:2000], time.time() + interval, task_id))
            else:
                connection.execute(
                    "UPDATE tasks SET last_run = ?, last_result = ?, "
                    "runs = runs + 1, enabled = 0 WHERE task_id = ?",
                    (time.time(), result[:2000], task_id))

    # -- reading ---------------------------------------------------------

    def _row(self, row: sqlite3.Row) -> Task:
        return Task(task_id=row["task_id"], goal=row["goal"],
                    next_run=row["next_run"],
                    interval_seconds=row["interval_seconds"],
                    created_at=row["created_at"],
                    created_by_device=row["created_by_device"],
                    last_run=row["last_run"], last_result=row["last_result"],
                    runs=row["runs"], enabled=bool(row["enabled"]))

    def list(self, *, include_disabled: bool = True) -> list[Task]:
        query = "SELECT * FROM tasks"
        if not include_disabled:
            query += " WHERE enabled = 1"
        with self._connect() as connection:
            return [self._row(r) for r in
                    connection.execute(query + " ORDER BY next_run").fetchall()]

    def get(self, task_id: str) -> Task | None:
        with self._connect() as connection:
            row = connection.execute("SELECT * FROM tasks WHERE task_id = ?",
                                     (task_id,)).fetchone()
            return self._row(row) if row else None

    def due(self, now: float | None = None) -> list[Task]:
        now = time.time() if now is None else now
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM tasks WHERE enabled = 1 AND next_run <= ? "
                "ORDER BY next_run", (now,)).fetchall()
            return [self._row(r) for r in rows]

    def stats(self) -> dict[str, Any]:
        with self._connect() as connection:
            total = connection.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
            active = connection.execute(
                "SELECT COUNT(*) FROM tasks WHERE enabled = 1").fetchone()[0]
            upcoming = connection.execute(
                "SELECT MIN(next_run) FROM tasks WHERE enabled = 1").fetchone()[0]
        return {"tasks": total, "enabled": active, "next_run": upcoming}
