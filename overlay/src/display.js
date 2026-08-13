// Making attacker-influenced text safe to *show*. The JavaScript half.
//
// `src/jarvis/display.py` is the same function in Python, and a test runs both
// over one corpus and asserts they agree character for character. Two
// implementations that drift is how you end up with a dialog showing something
// the audit log does not.
//
// Everything in an approval prompt is model-influenced by construction —
// `mail.send(to=…)` has to display whatever the model asked for, because that
// string *is* the action. So the requirement is that what the user reads is
// what the executor will act on, and two classes of character break that:
//
//   reordering    U+202E and relatives reverse the visual order of everything
//                 after them without changing a byte, so a value can render as
//                 a different value and can reach out of its slot.
//
//   disappearing  zero-width characters and C0 controls occupy no space, or
//                 rewrite the line, so what is displayed is not what is there.
//
// Both are answered by replacing every non-printing character with a visible
// token. Legitimate right-to-left text is deliberately *not* escaped — Hebrew
// and Arabic reorder implicitly with no control character involved, and
// escaping them would make the layer unusable for anyone writing in those
// scripts. That reordering is confined by `unicode-bidi: isolate` in style.css
// instead, which is why both halves are needed and neither is sufficient.

const ALWAYS_ESCAPED = new Set([
  0x061c, // ARABIC LETTER MARK
  0x200b, // ZERO WIDTH SPACE
  0x200c, // ZERO WIDTH NON-JOINER
  0x200d, // ZERO WIDTH JOINER
  0x200e, // LEFT-TO-RIGHT MARK
  0x200f, // RIGHT-TO-LEFT MARK
  0x2028, // LINE SEPARATOR
  0x2029, // PARAGRAPH SEPARATOR
  0x2060, // WORD JOINER
  0xfeff, // ZERO WIDTH NO-BREAK SPACE / BOM
]);

// Shared with display.py. Sixty ingested sources used to push the Approve
// button off screen, because this renderer had no cap while the Python one
// capped at five.
const MAX_TAINT_SOURCES = 5;

function needsEscape(codepoint) {
  return (
    codepoint < 0x20 || // C0 controls, including \n \r \t
    codepoint === 0x7f || // DELETE
    (codepoint >= 0x80 && codepoint <= 0x9f) || // C1 controls
    (codepoint >= 0x202a && codepoint <= 0x202e) || // bidi embedding/override
    (codepoint >= 0x2066 && codepoint <= 0x2069) || // bidi isolates
    (codepoint >= 0xfff9 && codepoint <= 0xfffb) || // interlinear annotation
    ALWAYS_ESCAPED.has(codepoint)
  );
}

/** Replace every non-printing character with `<U+XXXX>`. */
function visibleText(text) {
  if (text === null || text === undefined) return "";
  const source = String(text);
  if (source === "") return source;
  let out = "";
  // `for…of` iterates code points, matching Python's iteration over a str.
  //
  // Honesty about how much that buys today: indexing by UTF-16 unit instead
  // is currently *equivalent*, and a mutation proved it. Splitting a surrogate
  // pair yields two lone surrogates, neither of which is in an escape range,
  // and concatenating them back reproduces the original character. So the two
  // implementations would agree either way.
  //
  // It stays because that equivalence is an accident of the current escape
  // set. Add U+D800–U+DFFF to it — lone surrogates are invalid text and a
  // reasonable thing to want visible — and index iteration starts escaping
  // every emoji while Python does not.
  for (const character of source) {
    const codepoint = character.codePointAt(0);
    out += needsEscape(codepoint)
      ? "<U+" + codepoint.toString(16).toUpperCase().padStart(4, "0") + ">"
      : character;
  }
  return out;
}

/** Bound a displayed value, *after* escaping — so the limit counts what is on
 *  screen rather than what was in the string. */
function clampText(text, limit) {
  const max = limit === undefined ? 200 : limit;
  return text.length <= max ? text : text.slice(0, max) + "…";
}

/** The one call a renderer should make. */
function shownText(text, limit) {
  return clampText(visibleText(text), limit);
}

// So the cross-implementation test can require this file under node. The
// overlay loads it as a classic script and uses the top-level bindings.
if (typeof module !== "undefined" && module.exports) {
  module.exports = { visibleText, clampText, shownText, needsEscape,
                     MAX_TAINT_SOURCES };
}
