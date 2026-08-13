"""Making attacker-influenced text safe to *show*.

Everything in an approval prompt is model-influenced by construction. That is
not a bug to fix — `mail.send(to=…)` has to display whatever the model asked
for, because that string *is* the action being approved. The requirement is
narrower and harder: what the user reads must be what the executor will act
on, character for character.

Two ways that fails, and they are different problems:

**Reordering.** U+202E RIGHT-TO-LEFT OVERRIDE and its relatives reverse the
visual order of everything after them without changing a byte. An argument can
therefore render as a different argument. `alice@example.com` with an RLO in
front of it displays as `moc.elpmaxe@ecila`, and more usefully for an
attacker, a value can reach *out* of its slot and reorder the label next to
it.

**Disappearing.** Zero-width characters, C0 controls, and interlinear
annotation marks are invisible or actively rewrite a terminal line. `\\r` in a
value shown by the CLI moves the cursor to column zero, so a value can
overwrite the lines already printed above it and forge an entire prompt.

The answer is the same for both: **replace every non-printing character with a
visible token, and let the renderer isolate what is left.**

    <U+202E>   verbose, exact, ASCII, greppable, and — the point — identical
               in the Python renderer and the JavaScript one. A prettier
               choice (␊ from Control Pictures, say) would render differently
               in a terminal that lacks the font, and a security dialog is the
               wrong place to trade exactness for typography.

Legitimate right-to-left text is *not* escaped. Hebrew and Arabic letters
reorder implicitly, with no control character involved, and escaping them
would make the layer unusable for anyone who writes in those scripts while
buying nothing — the reordering they cause is confined by isolation, which is
the renderer's job. The overlay isolates with `unicode-bidi: isolate` and an
explicit `dir`. **A terminal has no isolation mechanism at all**, so for
`ApprovalPrompt.render` the escaping below is the entire defence, and a value
of mixed direction can still read oddly there.

`overlay/src/display.js` is the same function again, in JavaScript, and a test
runs both over one corpus and asserts they agree. Two implementations that
drift is how you get a dialog that shows something the audit log does not.
"""

from __future__ import annotations

_ALWAYS = frozenset(
    {
        0x061C,          # ARABIC LETTER MARK
        0x200B,          # ZERO WIDTH SPACE
        0x200C,          # ZERO WIDTH NON-JOINER
        0x200D,          # ZERO WIDTH JOINER
        0x200E,          # LEFT-TO-RIGHT MARK
        0x200F,          # RIGHT-TO-LEFT MARK
        0x2028,          # LINE SEPARATOR
        0x2029,          # PARAGRAPH SEPARATOR
        0x2060,          # WORD JOINER
        0xFEFF,          # ZERO WIDTH NO-BREAK SPACE / BOM
    }
)

MAX_TAINT_SOURCES = 5
"""How many taint sources a prompt lists before summarising the rest.

Shared with the overlay for a reason that is not cosmetic: the JavaScript
renderer had no cap at all, so sixty ingested sources pushed the Approve
button off screen. See README, and the geometry tests."""


def needs_escape(codepoint: int) -> bool:
    """True for anything that does not reliably occupy the space it claims."""
    return (
        codepoint < 0x20                      # C0 controls, including \n \r \t
        or codepoint == 0x7F                  # DELETE
        or 0x80 <= codepoint <= 0x9F          # C1 controls
        or 0x202A <= codepoint <= 0x202E      # explicit bidi embedding/override
        or 0x2066 <= codepoint <= 0x2069      # explicit bidi isolates
        or 0xFFF9 <= codepoint <= 0xFFFB      # interlinear annotation
        or codepoint in _ALWAYS
    )


def visible(text: str) -> str:
    """Replace every non-printing character with `<U+XXXX>`.

    Note that `\\n` and `\\t` are escaped too. In a terminal a newline inside a
    value forges a prompt line — a value of `x\\n  tier:   auto` adds a row to
    the rendered prompt that the broker never wrote — and in the overlay it
    consumes vertical space in a slot that is measured. Both renderers put one
    value in one place, so nothing legitimate needs a newline to survive.
    """
    if not text:
        return text
    return "".join(
        f"<U+{ord(character):04X}>" if needs_escape(ord(character)) else character
        for character in text
    )


def clamp(text: str, limit: int = 200) -> str:
    """Bound a displayed value's length, after escaping.

    Applied after `visible` so the limit counts what is on screen rather than
    what was in the string — otherwise a value of two thousand zero-width
    spaces truncates to nothing visible and the user reads an empty argument.
    """
    return text if len(text) <= limit else text[:limit] + "…"


def shown(text: str, limit: int = 200) -> str:
    """The one call a renderer should make. Escape, then clamp."""
    return clamp(visible(text), limit)
