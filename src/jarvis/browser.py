"""The agent's browser: Playwright, on a thread that owns it.

## Why a thread of its own

Playwright's synchronous API binds every object to the thread that created
it, and `/api/chat` starts a fresh worker thread per turn (see web/app.py).
A browser opened during turn one would therefore be unusable in turn two —
not slow, not stale, but a hard `greenlet` error from a different thread.

So the browser lives on one long-lived thread and calls are marshalled onto
it through a queue. The alternative — the async API — would put Playwright's
event loop in the same process as FastAPI's and make every tool body a
coroutine, which the tool contract (`(grant) -> Any`) does not allow.

## Why Playwright rather than the browser already on the machine

It would be less code to drive Chrome through AppleScript or CDP. It would
also mean every page the agent opens arrives as the signed-in user: their
cookies, their sessions, their saved cards. A prompt injection on a page would
then be acting with the user's own authority on every site they are logged
into, and nothing in the permission layer sits between a page and the
browser's own cookie jar.

This browser starts empty and stays empty. No profile, no cookies carried in,
a fresh context per session. A page it visits is talking to an anonymous
client, so the worst a hostile page can do is lie to the model — which is
what `Channel.BROWSER_DOM` and the taint boundary already assume.

The cost is real and worth stating: the agent cannot see anything behind a
login. That is a capability the user can grant deliberately, by signing in
through `browser.*` with approval at each step, and not one that leaks in by
default.
"""

from __future__ import annotations

import queue
import threading
from dataclasses import dataclass
from typing import Any, Callable

from jarvis.errors import JarvisError

START_TIMEOUT = 60.0
CALL_TIMEOUT = 60.0
NAVIGATION_TIMEOUT_MS = 20_000


class BrowserUnavailable(JarvisError):
    """Playwright is not installed, or its browser was never downloaded.

    Carries the command to fix it. A tool that reported "browser failed"
    without saying `playwright install chromium` sends the user to a search
    engine for a one-line answer.
    """


@dataclass(frozen=True)
class Found:
    """One element a person could act on.

    `position` is this element's place in the interactive-element query, and
    `ref` ("b3") is how a tool names it. The CSS that resolves a ref is built
    here and never shown: the generated selector for one button is two hundred
    characters of `:nth-match(a[href], button, input…)`, and an approval
    prompt quoting that is a prompt nobody reads. The user sees the role and
    the label — "button \"Submit\"" — which is what they can actually check.
    """

    position: int
    tag: str
    role: str
    text: str
    enabled: bool = True
    visible: bool = True

    @property
    def ref(self) -> str:
        return f"b{self.position}"

    @property
    def selector(self) -> str:
        return f":nth-match({INTERACTIVE}, {self.position + 1})"

    def descriptor(self) -> str:
        parts = [self.role or self.tag]
        if self.text:
            parts.append(f'"{self.text[:60]}"')
        if not self.enabled:
            parts.append("(disabled)")
        if not self.visible:
            parts.append("(hidden)")
        return " ".join(parts)

    def describe(self) -> str:
        return f"[{self.ref}] {self.descriptor()}"


class BrowserSession:
    """A Chromium instance and the thread that is allowed to touch it.

    Started lazily: constructing this does not launch a browser, because the
    server builds its tool list at startup and a 300MB cold start there would
    delay every launch for a capability most sessions never use.
    """

    def __init__(self, *, headless: bool = True):
        self.headless = headless
        self._calls: queue.Queue = queue.Queue()
        self._thread: threading.Thread | None = None
        self._ready: queue.Queue = queue.Queue()
        self._lock = threading.Lock()
        self.page: Any = None

    # -- lifecycle --------------------------------------------------------

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        with self._lock:
            if self.running:
                return
            self._thread = threading.Thread(
                target=self._serve, name="jarvis-browser", daemon=True)
            self._thread.start()
            try:
                outcome = self._ready.get(timeout=START_TIMEOUT)
            except queue.Empty:
                raise BrowserUnavailable(
                    f"the browser did not start within {START_TIMEOUT:.0f}s"
                ) from None
            if isinstance(outcome, BaseException):
                self._thread = None
                raise outcome

    def _serve(self) -> None:
        """The owner thread. Everything Playwright touches happens here."""
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self._ready.put(BrowserUnavailable(
                "Playwright is not installed. Run: "
                "pip install playwright && playwright install chromium"))
            return

        try:
            with sync_playwright() as driver:
                try:
                    browser = driver.chromium.launch(headless=self.headless)
                except Exception as exc:  # noqa: BLE001
                    detail = str(exc)
                    if "Executable doesn't exist" in detail or "playwright install" in detail:
                        self._ready.put(BrowserUnavailable(
                            "Chromium was never downloaded. Run: "
                            "playwright install chromium"))
                    else:
                        self._ready.put(BrowserUnavailable(
                            f"Chromium would not launch: {detail.splitlines()[0]}"))
                    return

                # A fresh context: no profile, no cookies carried in. See the
                # module docstring — this is the isolation, not a default.
                context = browser.new_context()
                context.set_default_timeout(NAVIGATION_TIMEOUT_MS)
                self.page = context.new_page()
                self._ready.put(None)

                while True:
                    job = self._calls.get()
                    if job is None:
                        break
                    work, answers = job
                    try:
                        answers.put(("ok", work(self.page)))
                    except BaseException as exc:  # noqa: BLE001 - relayed
                        answers.put(("error", exc))
                try:
                    context.close()
                    browser.close()
                except Exception:  # noqa: BLE001 - shutting down anyway
                    pass
        finally:
            self.page = None

    def stop(self) -> str:
        with self._lock:
            if not self.running:
                return "the browser was not running"
            self._calls.put(None)
            thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout=10)
        return "browser closed"

    # -- the only way in --------------------------------------------------

    def call(self, work: Callable[[Any], Any], *, timeout: float = CALL_TIMEOUT) -> Any:
        """Run `work(page)` on the owner thread and return what it returns."""
        self.start()
        answers: queue.Queue = queue.Queue()
        self._calls.put((work, answers))
        try:
            kind, payload = answers.get(timeout=timeout)
        except queue.Empty:
            raise BrowserUnavailable(
                f"the browser did not answer within {timeout:.0f}s; the page "
                f"may be waiting on a dialog. Try browser.close."
            ) from None
        if kind == "error":
            raise payload
        return payload


# ---------------------------------------------------------------------------
# Page reading. Kept here rather than in the tool bodies because it runs on
# the browser thread and must not close over anything else.
# ---------------------------------------------------------------------------

INTERACTIVE = (
    "a[href], button, input:not([type=hidden]), select, textarea, "
    "[role=button], [role=link], [role=textbox], [role=checkbox], [role=tab], "
    "[contenteditable=true]"
)

MAX_ELEMENTS = 120
MAX_TEXT = 20_000


def collect(page: Any, limit: int = MAX_ELEMENTS) -> list[Found]:
    """Every element a person could act on, in the order the page declares them.

    Hidden elements are skipped but still consume a position, so a ref always
    resolves to the same node the walk saw. Renumbering to make the refs
    contiguous would quietly shift every ref by one each time something
    hidden appeared, which is the kind of off-by-one that clicks the wrong
    button and reports success.
    """
    found: list[Found] = []
    for position, handle in enumerate(page.query_selector_all(INTERACTIVE)):
        if len(found) >= limit:
            break
        try:
            if not handle.is_visible():
                continue
            tag = (handle.evaluate("e => e.tagName") or "").casefold()
            text = (handle.inner_text() or "").strip()
            if not text:
                text = (handle.get_attribute("aria-label")
                        or handle.get_attribute("placeholder")
                        or handle.get_attribute("value") or "").strip()
            found.append(Found(
                position=position,
                tag=tag,
                role=(handle.get_attribute("role") or tag),
                text=" ".join(text.split())[:120],
                enabled=handle.is_enabled(),
                visible=True,
            ))
        except Exception:  # noqa: BLE001 - an element that vanished mid-walk
            continue
    return found


def describe_at(page: Any, position: int) -> Found | None:
    """What is at a ref's position *now*.

    The counterpart to `osadapter.element_at`, and it exists for the same
    reason: a ref read from an earlier `browser.elements` names a position in
    a page that may since have re-rendered. This re-reads it immediately
    before the action so the caller's expectation can be checked against what
    is actually there.
    """
    handles = page.query_selector_all(INTERACTIVE)
    if position < 0 or position >= len(handles):
        return None
    handle = handles[position]
    try:
        tag = (handle.evaluate("e => e.tagName") or "").casefold()
        text = (handle.inner_text() or "").strip()
        if not text:
            text = (handle.get_attribute("aria-label")
                    or handle.get_attribute("placeholder")
                    or handle.get_attribute("value") or "").strip()
        return Found(
            position=position,
            tag=tag,
            role=(handle.get_attribute("role") or tag),
            text=" ".join(text.split())[:120],
            enabled=handle.is_enabled(),
            visible=handle.is_visible(),
        )
    except Exception:  # noqa: BLE001
        return None


def page_text(page: Any, limit: int = MAX_TEXT) -> str:
    text = page.evaluate(
        "() => (document.body ? document.body.innerText : '')") or ""
    text = "\n".join(line.strip() for line in text.splitlines() if line.strip())
    if len(text) > limit:
        text = text[:limit] + f"\n…[truncated at {limit} characters]"
    return text
