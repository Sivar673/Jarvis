"""What must never reach a hosted model, decided without a model.

The user's instruction: his profile and context can go to a cloud provider —
"it can have my information for now" — but there must be a guardrail. Social
Security numbers, bank and card details, ID numbers, keys: "the Cloud LLM
should not have access to any of that", and the scan should decide for itself
what is too important to take in.

## What this can and cannot see

The scanner in `profile.py` never opens a file, so a Social Security number
sitting *inside* a PDF was never going to reach the profile in the first
place. The exposure that does exist is narrower and easy to miss:

  - **Names.** A folder called `SSN-123-45-6789`, `passport_scan_A1234567` or
    `Chase statements 2026` is read by the walk, and the name alone is enough
    to leak the number or the fact.
  - **Command output.** Version strings and git identity. Mild, but it is
    text leaving the machine and it goes through the same sieve.

So this module judges short strings — names and values — and nothing else. It
is not a document classifier and must not be mistaken for one.

## Why patterns and words rather than a model

A classifier that decides what is too sensitive to send to a cloud model must
not itself need a cloud model, or the first thing it does with a Social
Security number is send it somewhere to ask whether it may be sent. A local
model is no better: it would be slow on every fact, and wrong in ways nobody
could predict from reading the code.

So: regular expressions with check digits where a format has them, and a word
list. Both are legible, both are testable, and both fail in a direction
someone can reason about.

## It over-withholds on purpose

`WITHHOLD_WORDS` catches a project genuinely called `tax-calculator` and a
folder of actual tax returns equally, and withholds both. That is the right
error. The cost of withholding a real project name is that the model does not
know about a folder; the cost of the reverse is a Social Security number in a
third party's logs. Those are not comparable, and the asymmetry should decide
every close call here.

What is withheld is still *counted*, and the count reaches the profile as
`profile.withheld`. The user can see that something was held back without the
thing itself being disclosed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

__all__ = ["Judgement", "assess", "sieve", "WITHHOLD_WORDS"]


@dataclass(frozen=True)
class Judgement:
    withhold: bool
    reason: str = ""


# -- formats with a shape --------------------------------------------------

_SSN = re.compile(r"\b\d{3}[-– ]\d{2}[-– ]\d{4}\b")
_IBAN = re.compile(r"\b[A-Z]{2}\d{2}[A-Z0-9]{11,30}\b")
_ROUTING = re.compile(r"\b(?:routing|aba)\D{0,12}\d{9}\b", re.I)
_LONG_DIGITS = re.compile(r"\b\d{9,19}\b")
_PASSPORT = re.compile(r"\b(?:passport|ppt)\D{0,12}[A-Z0-9]{6,9}\b", re.I)
_KEYLIKE = re.compile(
    r"(AKIA[0-9A-Z]{16}|ghp_[A-Za-z0-9]{20,}|sk-[A-Za-z0-9]{20,}"
    r"|gsk_[A-Za-z0-9]{20,}|AIza[A-Za-z0-9_-]{20,}|-----BEGIN)")

# -- words that describe a sensitive thing ---------------------------------

WITHHOLD_WORDS: frozenset[str] = frozenset({
    # Government identity
    "ssn", "social-security", "socialsecurity", "social security", "itin",
    "passport", "greencard", "green-card", "visa-application", "citizenship",
    "birth-certificate", "birthcertificate", "driverslicense", "drivers-license",
    "national-id", "nationalid", "tin",
    # Money
    "tax", "taxes", "taxreturn", "tax-return", "w2", "w-2", "1099", "1040",
    "bank", "banking", "statement", "statements", "payslip", "payroll",
    "paystub", "invoice-personal", "mortgage", "iban", "routing",
    "creditcard", "credit-card", "cardnumber", "brokerage", "401k", "ira",
    # "swift" alone is not here on purpose: it is the banking code *and* the
    # language, and on a developer's machine the language wins every time.
    # The bare word withheld `toolchain.swift` on the first real run, which
    # is exactly the kind of fact this profile exists to carry.
    "swift-code", "swiftcode", "bic",
    # Health
    "medical", "health-record", "healthrecord", "diagnosis", "prescription",
    "insurance", "hipaa", "patient",
    # Keys and recovery
    "seed-phrase", "seedphrase", "mnemonic", "wallet", "recovery-codes",
    "recoverycodes", "backup-codes", "2fa", "private-key", "privatekey",
    "keystore", "keypair", "credentials", "password", "passwords",
    # Legal and personal
    "will-and-testament", "custody", "divorce", "settlement", "nda-signed",
})
"""Substrings that mark a name as describing something too sensitive to send.

Matched case-insensitively against a normalised form of the name, so
`Tax_Returns_2026`, `tax returns 2026` and `TaxReturns2026` are all caught by
`tax`. Deliberately broad: see the module docstring on which direction to err
in.
"""

_SEPARATORS = re.compile(r"[\s_.]+")


def _luhn(digits: str) -> bool:
    """Check digit for payment cards, so `1234567890123456` is not a card."""
    total, alternate = 0, False
    for char in reversed(digits):
        value = ord(char) - 48
        if alternate:
            value *= 2
            if value > 9:
                value -= 9
        total += value
        alternate = not alternate
    return total % 10 == 0


def assess(text: str) -> Judgement:
    """Is this short string too sensitive to send to a hosted model?

    Order matters only for the quality of the reason given: a string that
    trips several rules is reported under the first, which is the most
    specific.
    """
    if not text:
        return Judgement(False)

    if _SSN.search(text):
        return Judgement(True, "looks like a Social Security number")
    if _KEYLIKE.search(text):
        return Judgement(True, "looks like key material")
    if _PASSPORT.search(text):
        return Judgement(True, "names a passport number")
    if _ROUTING.search(text):
        return Judgement(True, "names a bank routing number")
    if _IBAN.search(text):
        return Judgement(True, "looks like an IBAN")

    for run in _LONG_DIGITS.findall(text):
        if 13 <= len(run) <= 19 and _luhn(run):
            return Judgement(True, "looks like a payment card number")
        if len(run) >= 9:
            return Judgement(True, f"contains a {len(run)}-digit number")

    # Normalise separators so `Tax_Returns` and `tax-returns` read alike, then
    # look for a whole-word match. Substring matching would catch `tax` inside
    # `syntax` and withhold half a developer's machine.
    lowered = _SEPARATORS.sub("-", text.casefold())
    parts = set(lowered.split("-"))
    for word in WITHHOLD_WORDS:
        if word in parts or ("-" in word and word in lowered):
            return Judgement(True, f"name contains {word!r}")

    return Judgement(False)


def sieve(items: list[str]) -> tuple[list[str], int]:
    """Filter a list of names. Returns what survives and how many did not.

    The count is the point of returning it: the user should be able to see
    that something was withheld without the thing being named to see it.
    """
    kept, withheld = [], 0
    for item in items:
        if assess(item).withhold:
            withheld += 1
        else:
            kept.append(item)
    return kept, withheld
