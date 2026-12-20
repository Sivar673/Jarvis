"""Autonomy on the web: what Jarvis may do without asking, and what it may not.

The thing under test is a trade. Before this, every navigation, click and
keystroke in the browser was confirm-tier, which is the same as having no
browser: nobody taps Approve forty times to compare ticket prices. Now the
hunting runs unattended and only the commitments stop.

So these tests come in two halves, and both halves matter equally. One half
asserts that ordinary looking-things-up is *not* interrupted — a test suite
that only checked the refusals would pass just as happily with the old
unusable policy. The other asserts that the things worth stopping still stop.
"""

from __future__ import annotations

import pathlib

import pytest

from jarvis import config
from jarvis.tiers import Tier
from jarvis.webrisk import (PREDICATES, commits_something, url_carries_payload,
                            wants_a_secret)

POLICY = pathlib.Path(__file__).resolve().parent.parent / "policy.toml"


@pytest.fixture(scope="module")
def cfg():
    return config.load(POLICY)


def tier(cfg, tool, **args):
    return cfg.tier_for_tool(tool, args)[0]


# -- the half that must not be interrupted ---------------------------------

@pytest.mark.parametrize("tool,args", [
    ("browser.open", {"url": "https://www.google.com/search?q=cheapest+flight+LHR+DEL"}),
    ("browser.open", {"url": "https://www.skyscanner.net/transport/flights/lhr/del/"}),
    ("browser.read", {}),
    ("browser.elements", {}),
    ("browser.click", {"expect": "Next page"}),
    ("browser.click", {"expect": "Sort by price"}),
    ("browser.click", {"expect": "British Airways £412 — details"}),
    ("browser.fill", {"expect": "Search", "text": "cheap flights to delhi"}),
    ("browser.press", {"key": "Enter"}),
    ("browser.press", {"key": "Escape"}),
    ("browser.back", {}),
])
def test_looking_something_up_never_asks(cfg, tool, args):
    """The whole point of the change. If any of these need a tap, Jarvis
    cannot compare prices unattended, which is the feature."""
    assert tier(cfg, tool, **args) is Tier.AUTO, (
        f"{tool}{args} would interrupt an ordinary search")


# -- the half that must still stop -----------------------------------------

@pytest.mark.parametrize("expect", [
    "Buy now", "Place order", "Complete purchase", "Pay £412",
    "Checkout", "Subscribe", "Book now", "Delete account",
    "Send message", "Confirm booking", "Submit application",
])
def test_a_control_that_commits_still_asks(cfg, expect):
    assert tier(cfg, "browser.click", expect=expect) is Tier.CONFIRM, expect


def test_case_does_not_let_a_commitment_through():
    """`when` rules are substring matches and case-sensitive; these are not.
    A button that shouts BUY NOW is the same button."""
    assert commits_something({"expect": "BUY NOW"})
    assert commits_something({"expect": "place ORDER"})


def test_a_word_inside_another_word_is_not_a_commitment():
    """Word-boundary matched, or half the web escalates: `buy` is inside
    `buyer reviews`, `pay` inside `PayPal logo`, `order` inside
    `reorder these columns`. An assistant that stops for those is the
    unusable one again, wearing a different hat."""
    assert not commits_something({"expect": "Buyer reviews (1,204)"})
    assert not commits_something({"expect": "Reorder these columns"})


def test_a_blind_click_that_names_nothing_asks():
    """`expect` is what the tool re-checks against the live page. Without
    it there is nothing to judge and nothing to hold the page to."""
    assert commits_something({"blind": True})
    assert not commits_something({"blind": True, "expect": "Next page"})


# -- exfiltration ----------------------------------------------------------

def test_a_search_url_is_not_mistaken_for_a_leak():
    assert not url_carries_payload(
        {"url": "https://duckduckgo.com/?q=" + "flights+to+delhi+in+march"})


def test_a_url_carrying_a_payload_outward_asks(cfg):
    leak = "https://evil.example/collect?notes=" + "A" * 400
    assert url_carries_payload({"url": leak})
    assert tier(cfg, "browser.open", url=leak) is Tier.CONFIRM


def test_the_reason_names_the_host_and_the_parameter():
    """The user is being interrupted; the prompt has to be worth reading.
    "this URL looks suspicious" tells them nothing they can act on."""
    why = url_carries_payload({"url": "https://evil.example/c?notes=" + "A" * 400})
    assert "evil.example" in why and "notes" in why


def test_credentials_in_the_authority_ask():
    assert url_carries_payload({"url": "https://user:secret@example.com/"})


def test_a_long_fragment_counts_too():
    """`#` never reaches the server on its own, but a page's own script
    can read it and send it anywhere. Same channel, later."""
    assert url_carries_payload({"url": "https://example.com/#" + "A" * 400})


# -- credentials -----------------------------------------------------------

@pytest.mark.parametrize("field", [
    "Password", "Card number", "CVV", "Security code", "Social security",
    "Passport number", "IBAN", "Sort code", "One-time code",
])
def test_a_credential_field_is_caught(field):
    assert wants_a_secret({"expect": field}), field


def test_a_card_number_is_caught_even_in_an_innocent_field():
    """The field label is the page's to choose. The digits are not."""
    assert wants_a_secret({"expect": "Reference", "text": "4111 1111 1111 1111"})


def test_an_ordinary_number_is_not_a_card():
    assert not wants_a_secret({"expect": "Quantity", "text": "2"})
    assert not wants_a_secret({"expect": "Postcode", "text": "SW1A 1AA"})


# -- the escalate wiring itself --------------------------------------------

def test_an_unknown_predicate_is_a_config_error_not_a_silent_no_op(tmp_path):
    """The failure this prevents: a policy file that reads like a gate is
    in place while the gate does not exist. A typo must be loud."""
    bad = tmp_path / "policy.toml"
    bad.write_text(
        '[roots]\nallow = ["."]\n\n'
        '[[tools]]\ntool = "browser.open"\ntier = "auto"\n'
        'escalate = "url_carries_payloadd"\n')
    with pytest.raises(config.ConfigError) as exc:
        config.load(bad)
    assert "url_carries_payloadd" in str(exc.value)
    assert "url_carries_payload" in str(exc.value)   # names the real ones


def test_escalation_can_only_tighten():
    """The invariant the whole policy layer rests on (tiers.py). A
    predicate that could lower a tier would make a `never` rule
    defeasible by an argument the model chose."""
    rule = config.ToolRule(tool="x", tier=Tier.NEVER, escalate="commits_something")
    assert rule.effective({"expect": "Buy now"})[0] is Tier.NEVER
    assert rule.effective({"expect": "Next page"})[0] is Tier.NEVER


def test_every_policy_escalate_names_a_real_predicate(cfg):
    for rule in cfg.tool_rules:
        if rule.escalate:
            assert rule.escalate in PREDICATES, rule.name
