"""The guardrail on what leaves the machine.

The user's position: his profile may go to a hosted model, but Social
Security numbers, bank and card details, ID numbers and keys never may, and
the scan should decide that for itself.
"""

from __future__ import annotations

import pytest

from jarvis.sensitivity import assess, sieve


@pytest.mark.parametrize("text,why", [
    ("SSN-123-45-6789", "social security number in a folder name"),
    ("Tax_Returns_2026", "a folder of tax returns"),
    ("passport scan A1234567", "a passport number"),
    ("Chase bank statements", "bank statements"),
    ("medical-records", "health records"),
    ("wallet-seed-phrase", "a crypto recovery phrase"),
    ("4111111111111111", "a card number that passes Luhn"),
    ("routing 021000021", "a bank routing number"),
    ("recovery-codes", "2FA recovery codes"),
    ("AKIAIOSFODNN7EXAMPLE", "an AWS key id"),
    ("W2-2025", "a tax form"),
])
def test_the_things_he_named_are_withheld(text: str, why: str):
    assert assess(text).withhold, f"{text!r} should be withheld: {why}"


@pytest.mark.parametrize("text", [
    "rithish-portfolio", "IronInsight", "titan-metrics-api", "Jarvis",
    "Calculator", "node_modules", "Documents",
])
def test_ordinary_names_survive(text: str):
    assert not assess(text).withhold, f"{text!r} should not be withheld"


def test_a_substring_is_not_a_match():
    """`syntax` contains `tax`, and withholding it would be absurd.

    Whole-word matching against separator-normalised names, which is why
    `Tax_Returns` and `tax-returns` both match while `syntax-highlighter`
    does not.
    """
    assert not assess("syntax-highlighter").withhold
    assert assess("tax-returns").withhold
    assert assess("Tax_Returns").withhold


def test_a_sixteen_digit_number_is_only_a_card_if_it_checks_out():
    """Luhn, so an ordinary long id is not reported as a payment card."""
    assert assess("4111111111111111").reason == "looks like a payment card number"
    # Fails Luhn: still withheld as a long number, but not called a card.
    other = assess("1234567890123456")
    assert other.withhold and "card" not in other.reason


def test_swift_the_language_is_not_swift_the_banking_code():
    """A real false positive from the first run against this machine.

    The bare word withheld `toolchain.swift`, which is exactly the sort of
    fact the profile exists to carry.
    """
    assert not assess("Apple Swift version 6.1.2").withhold
    assert assess("swift-code").withhold


def test_the_sieve_counts_what_it_drops_without_naming_it():
    kept, withheld = sieve(["Jarvis", "SSN-123-45-6789", "portfolio"])
    assert kept == ["Jarvis", "portfolio"]
    assert withheld == 1


def test_withholding_is_reported_in_the_rendered_profile(tmp_path):
    """The user should see that something was held back, not what."""
    from jarvis.profile import scan

    (tmp_path / "Tax_Returns_2026").mkdir()
    (tmp_path / "Tax_Returns_2026" / "go.mod").write_text("")
    (tmp_path / "portfolio").mkdir()
    (tmp_path / "portfolio" / "package.json").write_text("{}")

    result = scan(home=tmp_path, budget=5.0)
    rendered = result.render()
    assert "Tax_Returns_2026" not in rendered
    assert "portfolio" in rendered
    assert "profile.withheld" in rendered
