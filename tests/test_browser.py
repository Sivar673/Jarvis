"""The agent's browser.

These drive a real Chromium against `data:` pages written by the test, so
nothing leaves the machine and no assertion depends on what some website
happens to say today. The whole file skips if Chromium was never downloaded.

What is being asserted:

  1. **The browser is not the user's browser.** A fresh context per session,
     no profile, no cookies carried in. A page is talking to an anonymous
     client, which is what makes `Channel.BROWSER_DOM` an honest label.
  2. **A target resolves to exactly one element, or refuses.** A CSS selector
     is a late-resolving argument and `fs.patch`'s rule applies: zero or
     several matches is a refusal, not a guess.
  3. **What a ref points at is re-read immediately before the action.** Same
     contract as `gui.click`, and the DOM makes it easy to prove — the test
     rewrites the page between reading the elements and clicking one.
"""

from __future__ import annotations

import pytest

from jarvis.autonomy import NEVER_AUTOMATIC
from jarvis.broker import Broker
from jarvis.browser import BrowserSession, collect
from jarvis.config import PolicyConfig, ToolRule
from jarvis.device import host
from jarvis.provenance import Channel, TurnContext
from jarvis.servers import browse
from jarvis.tiers import Origin, Tier


def _chromium_present() -> bool:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return False
    try:
        with sync_playwright() as driver:
            return bool(driver.chromium.executable_path)
    except Exception:  # noqa: BLE001
        return False


pytestmark = pytest.mark.skipif(
    not _chromium_present(),
    reason="needs playwright and `playwright install chromium`")


FORM = (
    "data:text/html,<html><body>"
    "<h1>Order</h1><p>Confirm below.</p>"
    "<input placeholder='Email'>"
    "<button>Submit</button>"
    "<button disabled>Delete account</button>"
    "<a href='https://example.com'>Help</a>"
    "</body></html>"
)


@pytest.fixture(scope="module")
def session():
    live = BrowserSession()
    live.start()
    yield live
    live.stop()


@pytest.fixture
def env(tmp_path_factory, session):
    tmp = tmp_path_factory.mktemp("browse")
    root = (tmp / "work").resolve()
    root.mkdir(parents=True)
    config = PolicyConfig(
        roots=[root],
        # Auto so the bodies run; the shipped tiers are asserted separately.
        # Listed rather than globbed: `browser.*` is not a pattern the config
        # expands, and a rule that silently matches nothing would leave every
        # test below passing on the never-tier refusal instead of the body.
        tool_rules=[ToolRule(tool=name, tier=Tier.AUTO) for name in (
            "browser.open", "browser.read", "browser.elements", "browser.click",
            "browser.fill", "browser.press", "browser.back", "browser.close")],
        default_tier=Tier.NEVER,
        audit_path=tmp / "audit.jsonl",
        killswitch_path=tmp / "HALTED",
        queue_path=tmp / "queue.jsonl",
        memory_path=root / "memory.jsonl",
    )
    broker = Broker(config)
    return {"config": config, "broker": broker,
            "server": browse.build(broker, session), "session": session}


def run(env, tool, turn=None, **args):
    turn = turn if turn is not None else TurnContext(user_present=True, device=host())
    return env["server"].dispatch(tool, args, turn, origin=Origin.USER_DIRECTED)


def open_form(env):
    return run(env, "browser.open", url="https://example.com")


# ---------------------------------------------------------------------------
# 1. Isolation.
# ---------------------------------------------------------------------------


def test_the_browser_carries_no_cookies_into_a_new_session(session):
    """The capability this design buys, and the one it gives up.

    A page gets an anonymous client, so a prompt injection on it cannot act as
    the signed-in user. The price is that nothing behind a login is visible,
    and that price is the point.
    """
    session.call(lambda p: p.goto("data:text/html,<p>one</p>"))
    session.call(lambda p: p.context.add_cookies([{
        "name": "session", "value": "secret",
        "url": "https://example.com"}]))
    assert session.call(lambda p: len(p.context.cookies())) == 1

    session.stop()
    session.start()

    assert session.call(lambda p: p.context.cookies()) == []


def test_a_browser_started_in_one_thread_is_usable_from_another(session):
    """The reason the owner thread exists.

    `/api/chat` starts a fresh worker thread per turn, and Playwright's sync
    objects belong to their creating thread — so without the marshalling a
    browser opened in turn one raises from a different thread in turn two.
    """
    import threading

    session.call(lambda p: p.goto("data:text/html,<title>first</title><p>x</p>"))
    seen: dict[str, object] = {}

    def from_elsewhere():
        try:
            seen["title"] = session.call(lambda p: p.title())
        except BaseException as exc:  # noqa: BLE001
            seen["error"] = exc

    worker = threading.Thread(target=from_elsewhere)
    worker.start()
    worker.join(timeout=30)

    assert "error" not in seen, seen.get("error")
    assert seen["title"] == "first"


def test_reading_a_page_taints_the_turn_as_browser_dom(env):
    env["session"].call(lambda p: p.goto(FORM))
    turn = TurnContext(user_present=True, device=host())

    run(env, "browser.read", turn)

    assert [s.channel for s in turn.taint] == [Channel.BROWSER_DOM]


# ---------------------------------------------------------------------------
# 2. A target resolves to exactly one element, or refuses.
# ---------------------------------------------------------------------------


def test_a_selector_matching_several_elements_is_refused(env):
    """`fs.patch`'s rule, for the DOM. A selector that resolves to several is
    an argument that resolves after the user approved it."""
    env["session"].call(lambda p: p.goto(FORM))

    result = run(env, "browser.click", selector="button", expect="Submit")

    assert "refused" in result.text
    assert "matches 2 elements" in result.text
    assert "after you approved it" in result.text


def test_a_selector_matching_nothing_is_refused(env):
    env["session"].call(lambda p: p.goto(FORM))

    result = run(env, "browser.click", selector="#nope", expect="Submit")

    assert "refused" in result.text and "matches nothing" in result.text


def test_giving_both_a_ref_and_a_selector_is_refused(env):
    env["session"].call(lambda p: p.goto(FORM))

    result = run(env, "browser.click", ref="b0", selector="button", expect="x")

    assert "refused" in result.text and "not both" in result.text


def test_naming_no_target_is_refused(env):
    env["session"].call(lambda p: p.goto(FORM))

    assert "refused" in run(env, "browser.click", expect="Submit").text


def test_a_malformed_ref_says_what_a_ref_looks_like(env):
    env["session"].call(lambda p: p.goto(FORM))

    result = run(env, "browser.click", ref="button", expect="Submit")

    assert "refused" in result.text and "b0" in result.text


# ---------------------------------------------------------------------------
# 3. The target is re-read immediately before the action.
# ---------------------------------------------------------------------------


def test_a_click_refuses_when_the_page_re_rendered_under_the_ref(env):
    """The DOM version of the TOCTOU gap, and the easiest place to prove it.

    The refs are read from one page, the page is then replaced, and the ref
    now names something else. Nothing about the argument changed.
    """
    env["session"].call(lambda p: p.goto(FORM))
    elements = env["session"].call(collect)
    submit = next(e for e in elements if "Submit" in e.text)

    # The replacement keeps at least as many interactive elements, so the ref
    # still *resolves* — it just resolves to something else. A shorter page
    # would refuse for running off the end, which is the easy case and is
    # covered separately; this is the one that would otherwise click.
    env["session"].call(lambda p: p.goto(
        "data:text/html,<input placeholder='Search'>"
        "<button>Delete everything</button><a href='#'>More</a>"))

    result = run(env, "browser.click", ref=submit.ref, expect="Submit")

    assert "refused" in result.text
    assert "Delete everything" in result.text
    assert "Submit" in result.text


def test_a_ref_past_the_end_of_the_page_is_refused(env):
    env["session"].call(lambda p: p.goto(FORM))

    result = run(env, "browser.click", ref="b99", expect="Submit")

    assert "refused" in result.text and "re-render" in result.text.replace("-", "-")


def test_a_disabled_element_refuses_rather_than_reporting_success(env):
    env["session"].call(lambda p: p.goto(FORM))

    result = run(env, "browser.click", selector="button[disabled]",
                 expect="Delete account")

    assert "refused" in result.text and "disabled" in result.text


def test_a_click_with_neither_expect_nor_blind_is_refused(env):
    env["session"].call(lambda p: p.goto(FORM))

    result = run(env, "browser.click", selector="button:not([disabled])")

    assert "refused" in result.text and "blind=true" in result.text


def test_a_verified_click_actually_clicks(env):
    """The positive case, proved by the page changing."""
    env["session"].call(lambda p: p.goto(
        "data:text/html,<button onclick=\"document.title='clicked'\">Go</button>"))

    result = run(env, "browser.click", selector="button", expect="Go")

    assert result.ok and "clicked" in result.text
    assert env["session"].call(lambda p: p.title()) == "clicked"


def test_blind_works_and_says_so_in_the_result(env):
    env["session"].call(lambda p: p.goto(
        "data:text/html,<button onclick=\"document.title='hit'\">Go</button>"))

    result = run(env, "browser.click", selector="button", blind=True)

    assert result.ok and "without verifying" in result.text
    assert env["session"].call(lambda p: p.title()) == "hit"


# ---------------------------------------------------------------------------
# Navigation, and what the log keeps.
# ---------------------------------------------------------------------------


def test_only_http_and_https_may_be_opened(env):
    for url in ("file:///etc/passwd", "javascript:alert(1)", "ftp://x/y"):
        result = run(env, "browser.open", url=url)
        assert "refused" in result.text, url
        assert "http and https" in result.text


def test_filled_text_is_masked_in_the_audit_log(env):
    """A form field is as likely to be a password box as a search box."""
    secret = "correct-horse-battery-staple-form"
    env["session"].call(lambda p: p.goto(FORM))

    result = run(env, "browser.fill", selector="input", text=secret,
                 expect="Email")

    assert result.ok, result.text
    assert secret not in env["config"].audit_path.read_text()
    assert secret not in result.text
    assert f"{len(secret)} characters" in result.text
    assert env["session"].call(
        lambda p: p.input_value("input")) == secret


def test_the_shipped_policy_asks_about_what_commits_and_not_about_looking():
    """This replaces a test that held navigation and every page action at
    confirm. That was the safer-looking rule and it made the browser
    useless: comparing ticket prices across three sites is dozens of
    navigations and clicks, and nobody taps Approve dozens of times — so
    in practice the feature was never used, which is not the same as
    being safe, only quieter.

    The tier is now decided per call by webrisk.py. What this test pins
    is that the trade went the intended way in *both* directions: the
    looking is unattended, and the committing still stops.
    """
    from jarvis.config import load

    shipped = load()

    looking = [
        ("browser.open", {"url": "https://www.skyscanner.net/"}),
        ("browser.click", {"expect": "Next page"}),
        ("browser.fill", {"expect": "Search", "text": "flights to delhi"}),
        ("browser.press", {"key": "Enter"}),
        ("browser.read", {}),
        ("browser.elements", {}),
        ("browser.close", {}),
    ]
    for tool, args in looking:
        assert shipped.tier_for_tool(tool, args)[0] is Tier.AUTO, (tool, args)

    committing = [
        ("browser.open", {"url": "https://evil.example/?x=" + "A" * 400}),
        ("browser.click", {"expect": "Place order"}),
        ("browser.fill", {"expect": "Card number", "text": "4111111111111111"}),
    ]
    for tool, args in committing:
        assert shipped.tier_for_tool(tool, args)[0] is Tier.CONFIRM, (tool, args)


def test_no_autonomy_mode_grants_a_page_action_or_a_navigation():
    """Navigating is the one verb that can move data off the machine with no
    file ever being read."""
    for tool in ("browser.open", "browser.click", "browser.fill",
                 "browser.press"):
        assert tool in NEVER_AUTOMATIC, tool
    assert "browser.read" not in NEVER_AUTOMATIC


def test_tools_say_what_to_do_when_no_page_is_open(env):
    env["session"].stop()
    try:
        for tool in ("browser.read", "browser.elements", "browser.back"):
            assert "browser.open" in run(env, tool).text, tool
    finally:
        env["session"].start()


def test_a_missing_chromium_names_the_command_that_fixes_it(monkeypatch):
    """A tool that reported "browser failed" would send the user to a search
    engine for a one-line answer."""
    from jarvis.browser import BrowserUnavailable

    class NoBrowser(BrowserSession):
        def start(self):
            raise BrowserUnavailable(
                "Chromium was never downloaded. Run: playwright install chromium")

    broken = NoBrowser()
    with pytest.raises(BrowserUnavailable) as raised:
        broken.call(lambda p: None)
    assert "playwright install chromium" in str(raised.value)


def test_even_an_auto_tier_fill_will_not_type_a_card_number(env, session):
    """The backstop behind the confirm tier.

    Policy raises a fill at a payment field to confirm, so in the shipped
    config the user is asked first. This test removes that protection
    entirely — `env` tiers every browser tool at AUTO — and asserts the
    card still does not reach the page.

    That is the difference between "we warned you" and a rule. Approval
    must not be able to buy its way past entering a card number, because
    an approval prompt the user taps through in a hurry is exactly what
    every phishing flow already relies on.
    """
    from jarvis.webrisk import wants_a_secret

    # Loaded directly: browser.open refuses non-http schemes, and FORM is
    # a data: URL. The tool under test here is fill, not open.
    env["session"].call(lambda p: p.goto(FORM))
    card = "4111 1111 1111 1111"
    result = run(env, "browser.fill", selector="input", text=card,
                 expect="Card number")

    assert result.ok, result.text
    assert "refused" in result.text.lower(), result.text
    assert wants_a_secret({"expect": "Card number", "text": card})
    assert session.call(lambda p: p.input_value("input")) != card


def test_an_ordinary_fill_still_works_at_auto(env, session):
    """Guards the obvious failure mode of the test above: a refusal that
    refuses everything would satisfy it just as well."""
    env["session"].call(lambda p: p.goto(FORM))
    result = run(env, "browser.fill", selector="input",
                 text="flights to delhi", expect="Email")
    assert result.ok, result.text
    assert "refused" not in result.text.lower(), result.text
    assert session.call(lambda p: p.input_value("input")) == "flights to delhi"
