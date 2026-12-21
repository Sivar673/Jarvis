"""What today looks like: calendar, reminders, coursework.

The phone has had a `MorningBriefIntent` since the iOS work landed, and it
asked a question this machine could not answer. The agent had no calendar,
no deadlines and no coursework — so the brief was a well-plumbed route to
nothing. This module is the other end of it.

## Reading the calendar

Not with AppleScript. `every event of c whose start date >= ...` walks every
event in every calendar through Apple Events; measured here it had not
returned after 20 seconds and had to be killed. EventKit resolves the same
question with a predicate the store handles itself: the compiled helper in
`mac/agenda.swift` answers in about a second.

It is compiled on demand rather than committed, because a checked-in binary
is unreviewable and this one asks for calendar access.

## Saying what you could not see

Every source reports its own failure separately, and the brief prints it.
An empty calendar and a calendar you lack permission to read look identical
from here, and "nothing on today" when there are three meetings is the worst
thing a morning brief can do — worse than not running, because the user
acts on it. `unavailable` is therefore part of the output, never a log line.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

HELPER_SOURCE = Path(__file__).resolve().parent / "mac" / "agenda.swift"
HELPER_PLIST = Path(__file__).resolve().parent / "mac" / "agenda.plist"
HELPER_BUNDLE = Path.home() / ".jarvis" / "bin" / "Jarvis Agenda.app"
HELPER_CACHE = HELPER_BUNDLE / "Contents" / "MacOS" / "agenda"
"""Inside a bundle, not loose on disk.

TCC attaches its answer to a bundle identity. A bare executable asking for
calendar access is refused outright — not denied by the user, never even
shown: the request returns false in under 200ms and the authorization status
stays `notDetermined`, which is the system saying nobody ever asked.
Measured both ways on this machine before the bundle went in."""

AGENDA_TIMEOUT = 30.0
"""Generous, because the first run shows a permission dialog and waits for
a human. Later runs take about a second."""

CANVAS_TIMEOUT = 10.0


@dataclass
class Item:
    """One line of the brief."""

    what: str
    when: datetime | None = None
    where: str = ""
    source: str = ""
    overdue: bool = False
    all_day: bool = False


@dataclass
class Brief:
    day: datetime
    events: list[Item] = field(default_factory=list)
    due: list[Item] = field(default_factory=list)
    unavailable: list[str] = field(default_factory=list)
    """Sources that could not be read, and why. Printed, never swallowed."""

    @property
    def empty(self) -> bool:
        return not self.events and not self.due


# -- the calendar and reminders -------------------------------------------

def helper_path(*, build: bool = True) -> Path | None:
    """The compiled EventKit helper, building it if needed.

    Returns None when it cannot be built — no Xcode toolchain, or a
    compile failure. The caller reports that as an unavailable source
    rather than treating the day as empty.
    """
    if HELPER_CACHE.exists():
        # The plist is an input to the build, not decoration: a binary built
        # before it existed carries no usage description and is denied by TCC
        # without ever prompting, so it must trigger a rebuild like the source.
        inputs = [HELPER_SOURCE, HELPER_PLIST]
        newest = max(f.stat().st_mtime for f in inputs if f.exists())
        if HELPER_CACHE.stat().st_mtime >= newest:
            return HELPER_CACHE
    if not build:
        return None
    swiftc = shutil.which("swiftc") or shutil.which("xcrun")
    if not swiftc or not HELPER_SOURCE.exists():
        return None

    HELPER_CACHE.parent.mkdir(parents=True, exist_ok=True)
    command = [swiftc, "swiftc"] if Path(swiftc).name == "xcrun" else [swiftc]
    command += ["-O", "-o", str(HELPER_CACHE)]
    if HELPER_PLIST.exists():
        # Link the usage descriptions into the executable itself. macOS will
        # not show a calendar or reminders dialog for a binary that does not
        # say why it wants them; it denies the request outright instead.
        command += ["-Xlinker", "-sectcreate", "-Xlinker", "__TEXT",
                    "-Xlinker", "__info_plist", "-Xlinker", str(HELPER_PLIST)]
    command += [str(HELPER_SOURCE)]
    try:
        done = subprocess.run(command, capture_output=True, timeout=120,
                              shell=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0 or not HELPER_CACHE.exists():
        return None
    _write_bundle_plist()
    _sign(HELPER_BUNDLE)
    return HELPER_CACHE


HELPER_IDENTIFIER = "com.jarvis.agenda"
"""Must match CFBundleIdentifier in agenda.plist: TCC keys its answer on it."""


def _write_bundle_plist() -> None:
    """Put the usage descriptions where a bundle keeps them."""
    target = HELPER_BUNDLE / "Contents" / "Info.plist"
    target.parent.mkdir(parents=True, exist_ok=True)
    if HELPER_PLIST.exists():
        target.write_bytes(HELPER_PLIST.read_bytes())


def _sign(bundle: Path) -> None:
    """Re-sign so the signature covers the embedded Info.plist.

    swiftc leaves a "linker-signed" ad-hoc signature, which does not hash the
    __TEXT,__info_plist section — `codesign -dv` reports "Info.plist=not
    bound". TCC will not read a usage description the signature does not
    cover, so the dialog never appears and the request comes back denied with
    the status still `notDetermined`: asked, from the caller's point of view,
    but never asked as far as the system is concerned.

    Best effort. A machine without `codesign` still gets a working binary for
    every other purpose, and the calendar is reported unavailable as before
    rather than the whole brief failing.
    """
    codesign = shutil.which("codesign")
    if not codesign:
        return
    try:
        subprocess.run(
            [codesign, "--force", "--sign", "-",
             "--identifier", HELPER_IDENTIFIER, str(bundle)],
            capture_output=True, timeout=60, shell=False)
    except (OSError, subprocess.SubprocessError):
        pass


def agenda(*, days: int = 1, timeout: float = AGENDA_TIMEOUT
           ) -> tuple[list[Item], list[Item], list[str]]:
    """Today's events and due reminders, from EventKit."""
    binary = helper_path()
    if binary is None:
        return [], [], ["calendar and reminders: no Swift toolchain to build "
                        "the EventKit helper (install Xcode command line tools)"]
    try:
        done = subprocess.run([str(binary), str(days)], capture_output=True,
                              timeout=timeout, shell=False, text=True)
    except subprocess.TimeoutExpired:
        return [], [], ["calendar and reminders: timed out (a permission "
                        "dialog may be waiting for you)"]
    except OSError as exc:
        return [], [], [f"calendar and reminders: {exc}"]

    if done.returncode != 0:
        detail = (done.stderr or "").strip().splitlines()
        return [], [], [f"calendar and reminders: helper failed"
                        f"{': ' + detail[-1] if detail else ''}"]
    try:
        payload = json.loads(done.stdout or "{}")
    except json.JSONDecodeError:
        return [], [], ["calendar and reminders: unreadable helper output"]

    events = [Item(what=e.get("title", ""),
                   when=_parse(e.get("start")),
                   where=e.get("where", ""),
                   all_day=bool(e.get("allday")),
                   source=e.get("calendar") or "calendar")
              for e in payload.get("events", [])]
    due = [Item(what=r.get("title", ""),
                when=_parse(r.get("due")),
                overdue=bool(r.get("overdue")),
                source=r.get("list") or "reminders")
           for r in payload.get("reminders", [])]

    unavailable = []
    status = payload.get("status") or {}
    for name in payload.get("denied", []):
        pane = "Calendars" if name == "calendar" else "Reminders"
        if status.get(name) == "never-asked":
            # No dialog was shown, so there is nothing in System Settings to
            # switch on — an app that never asked is never listed. Sending
            # the user to that pane is the unhelpful answer this build used
            # to give, and it cost an evening to see through.
            unavailable.append(
                f"{name}: macOS would not show the permission dialog. This "
                f"happens when the terminal's owning app runs the hardened "
                f"runtime without the {name} entitlement — it refuses on "
                f"your behalf before you are asked. Run `jarvis brief` from "
                f"Terminal.app (or iTerm) and accept the dialog. The grant "
                f"belongs to that terminal, not to Jarvis, so run Jarvis "
                f"from there too — this one will keep saying this.")
        else:
            unavailable.append(
                f"{name}: Jarvis has no access. System Settings -> Privacy & "
                f"Security -> {pane}")
    return events, due, unavailable


def _parse(text: str | None) -> datetime | None:
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None


# -- Canvas ----------------------------------------------------------------

def canvas(url: str, token: str, *, days: int = 7,
           timeout: float = CANVAS_TIMEOUT
           ) -> tuple[list[Item], list[str]]:
    """Upcoming coursework from a Canvas instance.

    Canvas is per-institution: there is no host to default to, so an
    unconfigured Canvas is reported as unconfigured rather than guessed at.
    """
    if not url or not token:
        return [], []

    url = url.rstrip("/")
    if not url.startswith(("http://", "https://")):
        return [], [f"canvas: {url!r} is not a URL"]

    start = datetime.now(timezone.utc)
    end = start + timedelta(days=days)
    query = (f"{url}/api/v1/planner/items"
             f"?start_date={start.date().isoformat()}"
             f"&end_date={end.date().isoformat()}&per_page=50")
    request = urllib.request.Request(
        query, headers={"Authorization": f"Bearer {token}",
                        "Accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode())
    except urllib.error.HTTPError as exc:
        hint = (" (the token may be expired — Canvas tokens can be revoked "
                "by the institution)" if exc.code in (401, 403) else "")
        return [], [f"canvas: HTTP {exc.code}{hint}"]
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return [], [f"canvas: {exc}"]

    items: list[Item] = []
    for entry in payload if isinstance(payload, list) else []:
        plannable = entry.get("plannable") or {}
        title = plannable.get("title") or entry.get("plannable_type") or ""
        at = _parse(plannable.get("due_at") or plannable.get("todo_date")
                    or entry.get("plannable_date"))
        if not title:
            continue
        items.append(Item(what=title, when=at,
                          source=entry.get("context_name") or "canvas",
                          overdue=bool(at and at < start)))
    return items, []


# -- putting it together ---------------------------------------------------

def gather(settings=None, *, days: int = 1, now: datetime | None = None
           ) -> Brief:
    """Everything, with each source failing on its own."""
    moment = now or datetime.now()
    brief = Brief(day=moment)

    events, due, trouble = agenda(days=days)
    brief.events.extend(events)
    brief.due.extend(due)
    brief.unavailable.extend(trouble)

    url = getattr(settings, "canvas_url", "") if settings else ""
    token = getattr(settings, "canvas_token", "") if settings else ""
    if url and token:
        coursework, trouble = canvas(url, token)
        brief.due.extend(coursework)
        brief.unavailable.extend(trouble)

    brief.due.sort(key=lambda i: (i.when is None, i.when or moment))
    return brief


def render(brief: Brief) -> str:
    """The brief as the user hears it.

    Deliberately plain: this text is read aloud by the phone as often as it
    is read on screen, so it carries no table drawing and no decoration
    that would be spoken as noise.
    """
    lines = [brief.day.strftime("%A %-d %B")]

    if brief.events:
        lines.append("")
        lines.append("On your calendar:")
        for item in brief.events:
            when = ("all day" if item.all_day
                    else item.when.strftime("%-I:%M %p").lower()
                    if item.when else "sometime")
            where = f" — {item.where}" if item.where else ""
            lines.append(f"  {when}  {item.what}{where}")
    elif "calendar" not in " ".join(brief.unavailable):
        lines.append("")
        lines.append("Nothing on your calendar.")

    if brief.due:
        lines.append("")
        lines.append("Due:")
        for item in brief.due:
            when = item.when.strftime("%-d %b, %-I:%M %p").lower() if item.when \
                else "no date"
            flag = "overdue — " if item.overdue else ""
            lines.append(f"  {flag}{item.what} ({when}, {item.source})")

    if brief.unavailable:
        lines.append("")
        lines.append("Could not check:")
        for reason in brief.unavailable:
            lines.append(f"  {reason}")

    return "\n".join(lines)
