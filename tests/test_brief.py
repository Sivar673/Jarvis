"""The morning brief.

The failure this file mostly guards against is not a crash. It is a brief
that says "nothing on today" because it could not read the calendar — which
the user acts on, which is worse than no brief at all.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from jarvis.brief import Brief, Item, agenda, canvas, gather, render


# -- the silent-empty failure ---------------------------------------------

def test_a_blocked_calendar_never_reads_as_an_empty_day(monkeypatch, tmp_path):
    """The whole reason `unavailable` exists.

    An empty calendar and a calendar Jarvis cannot open look identical from
    the EventKit helper. Reporting the second as the first tells the user
    they are free when they have three meetings.
    """
    fake = tmp_path / "agenda"
    fake.write_text("")
    monkeypatch.setattr("jarvis.brief.helper_path", lambda **k: fake)

    class Done:
        returncode = 0
        stdout = json.dumps({"events": [], "reminders": [],
                             "denied": ["calendar", "reminders"]})
        stderr = ""

    monkeypatch.setattr("jarvis.brief.subprocess.run", lambda *a, **k: Done())

    events, due, unavailable = agenda()
    assert events == [] and due == []
    assert len(unavailable) == 2
    assert any("calendar" in u for u in unavailable)

    text = render(Brief(day=datetime(2026, 12, 18), unavailable=unavailable))
    assert "Could not check" in text
    assert "Nothing on your calendar" not in text, \
        "a blocked calendar was rendered as a free day"


def test_an_actually_empty_day_says_so(monkeypatch, tmp_path):
    """The other side: nothing to do is a real and useful answer."""
    text = render(Brief(day=datetime(2026, 12, 18)))
    assert "Nothing on your calendar" in text
    assert "Could not check" not in text


def test_a_missing_toolchain_is_reported_not_swallowed(monkeypatch):
    monkeypatch.setattr("jarvis.brief.helper_path", lambda **k: None)
    events, due, unavailable = agenda()
    assert events == [] and due == []
    assert unavailable and "toolchain" in unavailable[0]


def test_a_hung_permission_dialog_is_reported(monkeypatch, tmp_path):
    """The first run shows a TCC prompt and blocks until a human answers."""
    import subprocess

    fake = tmp_path / "agenda"
    fake.write_text("")
    monkeypatch.setattr("jarvis.brief.helper_path", lambda **k: fake)

    def hang(*a, **k):
        raise subprocess.TimeoutExpired(cmd="agenda", timeout=30)

    monkeypatch.setattr("jarvis.brief.subprocess.run", hang)
    _events, _due, unavailable = agenda()
    assert "permission dialog" in unavailable[0]


# -- parsing ---------------------------------------------------------------

def test_events_and_reminders_are_parsed(monkeypatch, tmp_path):
    fake = tmp_path / "agenda"
    fake.write_text("")
    monkeypatch.setattr("jarvis.brief.helper_path", lambda **k: fake)

    class Done:
        returncode = 0
        stdout = json.dumps({
            "events": [{"title": "Standup", "start": "2026-12-18T09:30:00Z",
                        "end": "2026-12-18T09:45:00Z", "allday": False,
                        "calendar": "Work", "where": "Zoom"}],
            "reminders": [{"title": "Renew passport",
                           "due": "2026-12-17T12:00:00Z",
                           "overdue": True, "list": "Admin"}],
            "denied": []})
        stderr = ""

    monkeypatch.setattr("jarvis.brief.subprocess.run", lambda *a, **k: Done())
    events, due, unavailable = agenda()
    assert unavailable == []
    assert events[0].what == "Standup" and events[0].where == "Zoom"
    assert due[0].overdue is True


def test_unreadable_helper_output_does_not_crash_the_brief(monkeypatch, tmp_path):
    fake = tmp_path / "agenda"
    fake.write_text("")
    monkeypatch.setattr("jarvis.brief.helper_path", lambda **k: fake)

    class Done:
        returncode = 0
        stdout = "not json at all"
        stderr = ""

    monkeypatch.setattr("jarvis.brief.subprocess.run", lambda *a, **k: Done())
    _e, _d, unavailable = agenda()
    assert "unreadable" in unavailable[0]


# -- Canvas ----------------------------------------------------------------

def test_canvas_unconfigured_is_silent_not_an_error():
    """Most people will never configure Canvas. It must not nag them."""
    items, unavailable = canvas("", "")
    assert items == [] and unavailable == []


def test_canvas_rejects_a_host_that_is_not_a_url():
    items, unavailable = canvas("canvas.school.edu", "token")
    assert items == []
    assert "not a URL" in unavailable[0]


def test_an_expired_canvas_token_says_what_to_do(monkeypatch):
    import urllib.error

    def refuse(*a, **k):
        raise urllib.error.HTTPError("u", 401, "Unauthorized", {}, None)

    monkeypatch.setattr("jarvis.brief.urllib.request.urlopen", refuse)
    items, unavailable = canvas("https://canvas.school.edu", "stale")
    assert items == []
    assert "401" in unavailable[0] and "expired" in unavailable[0]


def test_canvas_items_are_parsed(monkeypatch):
    import io

    payload = json.dumps([
        {"context_name": "CS 101",
         "plannable": {"title": "Problem set 4",
                       "due_at": "2026-12-20T23:59:00Z"}},
        {"context_name": "CS 101", "plannable": {}},   # no title: skipped
    ]).encode()

    class Response(io.BytesIO):
        def __enter__(self): return self
        def __exit__(self, *a): return False

    monkeypatch.setattr("jarvis.brief.urllib.request.urlopen",
                        lambda *a, **k: Response(payload))
    items, unavailable = canvas("https://canvas.school.edu", "tok")
    assert unavailable == []
    assert len(items) == 1
    assert items[0].what == "Problem set 4" and items[0].source == "CS 101"


# -- rendering -------------------------------------------------------------

def test_the_brief_is_spoken_so_it_carries_no_decoration():
    """The phone reads this aloud. Box drawing becomes noise."""
    brief = Brief(day=datetime(2026, 12, 18),
                  events=[Item(what="Standup",
                               when=datetime(2026, 12, 18, 9, 30))])
    text = render(brief)
    for junk in ("|", "─", "┌", "*", "#", "•"):
        assert junk not in text, f"{junk!r} would be read aloud"


def test_due_items_sort_by_when_with_undated_last():
    now = datetime(2026, 12, 18)
    brief = Brief(day=now, due=[
        Item(what="no date"),
        Item(what="later", when=now + timedelta(days=2)),
        Item(what="sooner", when=now + timedelta(hours=2)),
    ])
    brief.due.sort(key=lambda i: (i.when is None, i.when or now))
    assert [i.what for i in brief.due] == ["sooner", "later", "no date"]


def test_overdue_is_called_out():
    brief = Brief(day=datetime(2026, 12, 18),
                  due=[Item(what="Renew passport", overdue=True,
                            when=datetime(2026, 12, 1))])
    assert "overdue" in render(brief)


# -- the tool --------------------------------------------------------------

def test_the_agenda_tool_is_registered_and_reads_untrusted(tmp_path):
    """A meeting title is attacker-controllable: anyone who can send an
    invitation can put text in one."""
    from jarvis.audit import AuditLog
    from jarvis.broker import Broker
    from jarvis.config import PolicyConfig
    from jarvis.servers.agenda import build
    from pathlib import Path

    config = PolicyConfig(policy_path=tmp_path / "p.toml",
                          audit_path=tmp_path / "a.jsonl", roots=[tmp_path])
    server = build(Broker(config, audit=AuditLog(config.audit_path)))
    names = [entry["name"] for entry in server.manifest()]
    assert names == ["agenda.today"]

    # The channel is what matters: event titles arrive from anyone who can
    # send an invitation, so they must taint the turn like any file read.
    source = (Path(__file__).resolve().parent.parent / "src" / "jarvis"
              / "servers" / "agenda.py").read_text()
    assert "channel=Channel.FILE" in source
    assert "writes=False" in source
