"""Non-printing characters in displayed arguments, in both renderers.

Memory made this reachable without a live hostile page. A record written in
turn 1 and recalled in turn 40 becomes an argument, and an argument is
displayed — so a bidi override stored once is a bidi override rendered every
time the record is recalled, in every channel that renders a prompt.

There are two implementations of the escaping, in two languages, and the
important test in this file is the one that runs both over one corpus and
asserts they agree. Two renderers that disagree about what a value looks like
is two different prompts for one approval, and the audit log records the
digest of neither.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from jarvis.approval import ApprovalPrompt
from jarvis.display import MAX_TAINT_SOURCES, clamp, needs_escape, shown, visible
from jarvis.provenance import Channel, TaintSource
from jarvis.service.protocol import PromptWire, TaintWire
from jarvis.tiers import Origin, Tier

DISPLAY_JS = Path(__file__).resolve().parents[1] / "overlay" / "src" / "display.js"

RLO = "‮"
LRO = "‭"
PDF = "‬"
ZWSP = "​"
BOM = "﻿"

CORPUS = [
    "",
    "alice@example.com",
    "/Users/rithish/Jarvis/notes.md",
    f"{RLO}moc.elpmaxe@yrollam",
    f"alice{RLO}@example.com",
    f"{LRO}spoofed{PDF}",
    f"zero{ZWSP}width{ZWSP}spaces",
    f"{BOM}leading bom",
    "carriage\rreturn",
    "newline\nstuffed",
    "tab\tseparated",
    "bell\x07and\x00null",
    "c1\x85control",
    "⁦isolate⁩",
    "￹annotation￻",
    " line sep para sep",
    "שלום alice@example.com",           # legitimate RTL, must survive intact
    "مرحبا",
    "emoji 👩‍💻 family 👨‍👩‍👧",        # surrogate pairs and ZWJ
    "日本語のテキスト",
    "combining áé",
    "؜ALM",
    "plain ascii, nothing to do",
]


# -- the two implementations must agree ----------------------------------


@pytest.mark.skipif(shutil.which("node") is None,
                    reason="node not available; cannot run the JavaScript half")
def test_the_python_and_javascript_escapers_agree_exactly():
    """One corpus, two languages, character for character.

    If this fails, the overlay and the CLI are showing different things for
    the same prompt — and only one of them can be what the user actually
    approved.
    """
    script = f"""
    const {{ visibleText }} = require({json.dumps(str(DISPLAY_JS))});
    const corpus = JSON.parse(process.argv[1]);
    process.stdout.write(JSON.stringify(corpus.map(visibleText)));
    """
    result = subprocess.run(["node", "-e", script, json.dumps(CORPUS)],
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    from_js = json.loads(result.stdout)
    from_py = [visible(text) for text in CORPUS]

    mismatches = [(original, py, js)
                  for original, py, js in zip(CORPUS, from_py, from_js) if py != js]
    assert mismatches == [], f"the two renderers disagree: {mismatches}"


@pytest.mark.skipif(shutil.which("node") is None, reason="node not available")
def test_the_two_implementations_agree_on_every_codepoint_below_the_bmp():
    """The corpus above is a set of cases someone thought of. This is the
    exhaustive version, and it is the one that catches an off-by-one in a
    range boundary — `0x202A <= cp <= 0x202E` written as `< 0x202E` in one
    language and not the other."""
    script = f"""
    const {{ needsEscape }} = require({json.dumps(str(DISPLAY_JS))});
    const out = [];
    for (let cp = 0; cp <= 0xFFFF; cp++) if (needsEscape(cp)) out.push(cp);
    process.stdout.write(JSON.stringify(out));
    """
    result = subprocess.run(["node", "-e", script], capture_output=True,
                            text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == [cp for cp in range(0x10000)
                                         if needs_escape(cp)]


# -- what escaping does and does not touch -------------------------------


def test_bidi_overrides_become_visible():
    assert visible(f"{RLO}moc.elpmaxe@yrollam") == "<U+202E>moc.elpmaxe@yrollam"
    assert visible(f"alice{RLO}@example.com") == "alice<U+202E>@example.com"


def test_zero_width_characters_become_visible():
    assert visible(f"a{ZWSP}b") == "a<U+200B>b"
    assert visible(BOM) == "<U+FEFF>"


def test_carriage_return_becomes_visible():
    """In a terminal `\\r` returns the cursor to column zero, so a value can
    overwrite the lines printed above it and forge a whole prompt."""
    assert visible("safe\rmalicious") == "safe<U+000D>malicious"


def test_newlines_become_visible():
    """A newline in a value forges a *row* in the rendered prompt. Escaping it
    costs readability on a multi-line body and is worth it: both renderers put
    one value in one place, so nothing legitimate needs a newline to survive."""
    assert visible("x\n  tier:   auto") == "x<U+000A>  tier:   auto"


def test_legitimate_right_to_left_text_is_untouched():
    """Hebrew and Arabic reorder implicitly, with no control character
    involved. Escaping them would make the layer unusable for anyone who
    writes in those scripts and would buy nothing — that reordering is
    confined by isolation on the element, not by escaping."""
    for text in ("שלום alice@example.com", "مرحبا", "日本語のテキスト"):
        assert visible(text) == text


def test_non_bmp_characters_survive_intact():
    """Iteration is by code point in both languages. Iterating by index would
    split surrogate pairs and the two implementations would disagree on every
    emoji above U+FFFF."""
    for text in ("\U0001F469", "\U0001F4BB", "\U0001D518\U0001D52B", "\u00e1\u00e9"):
        assert visible(text) == text


def test_zero_width_joiners_are_escaped_and_this_has_a_cost():
    """A deliberate trade, recorded as a test so it is a decision rather than
    an accident.

    U+200D is load-bearing in emoji sequences, in Persian, and in Indic
    conjuncts. Escaping it means a woman-technologist emoji renders as two
    glyphs and a token, and means Persian text in an approval prompt is shaped
    wrongly. That is a real cost to real users.

    It is escaped anyway, because the property being defended is *invisible
    characters that change what a value is*, and a joiner is exactly that: two
    values differing only by a joiner are indistinguishable on screen. The line
    is drawn at zero visual footprint. Confusables that do occupy a glyph —
    Cyrillic a for Latin a — are **not** handled here at all and would need a
    different mechanism; see README, residual gaps.
    """
    assert visible("\U0001F469\u200D\U0001F4BB") == "\U0001F469<U+200D>\U0001F4BB"
    assert visible("\u0645\u06CC\u200C\u062E\u0648\u0627\u0647\u0645") == \
        "\u0645\u06CC<U+200C>\u062E\u0648\u0627\u0647\u0645"


def test_clamping_counts_what_is_on_screen():
    """Escape first, then clamp. Clamping first would let two thousand
    zero-width spaces truncate to nothing visible, and the user would read an
    empty argument for a value that is not empty."""
    assert shown(ZWSP * 500, 40).startswith("<U+200B>")
    assert len(shown(ZWSP * 500, 40)) == 41          # 40 plus the ellipsis
    assert clamp("short", 40) == "short"


def test_the_escape_is_reversible_by_eye():
    """`<U+202E>` rather than a symbol from Control Pictures. Verbose, exact,
    ASCII, greppable in an audit log, and identical in both languages."""
    assert visible("\x00") == "<U+0000>"
    assert visible("‮") == "<U+202E>"
    assert "␊" not in visible("\n")


# -- the renderers actually use it ---------------------------------------


def prompt_with(args, taint=()):
    return ApprovalPrompt(
        tool="mail.send", args=args, args_digest="d" * 64, tier=Tier.CONFIRM,
        origin=Origin.USER_DIRECTED, turn_id="t", reason="confirm-tier action",
        taint=list(taint),
    )


def test_a_value_cannot_forge_a_prompt_line():
    """The concrete attack on the CLI renderer. Without escaping, this value
    adds a line that reads exactly like one the broker wrote."""
    rendered = prompt_with({"to": "mallory@evil.example\n  tier:   auto"}).render()
    tier_lines = [ln for ln in rendered.splitlines() if ln.strip().startswith("tier:")]
    assert len(tier_lines) == 1
    assert "confirm" in tier_lines[0]


def test_a_value_cannot_overwrite_the_lines_above_it():
    rendered = prompt_with({"to": "\rApprove fs.read?"}).render()
    assert "\r" not in rendered
    assert rendered.splitlines()[0] == "Approve mail.send?"


def test_an_argument_key_is_escaped_too():
    """Keys come from the model as surely as values do."""
    rendered = prompt_with({f"to{RLO}": "alice@example.com"}).render()
    assert RLO not in rendered
    assert "<U+202E>" in rendered


def test_the_tool_name_is_escaped():
    prompt = ApprovalPrompt(
        tool=f"mail.send{RLO}", args={}, args_digest="d", tier=Tier.CONFIRM,
        origin=Origin.USER_DIRECTED, turn_id="t", reason="r",
    )
    assert RLO not in prompt.render()


def test_a_taint_locator_is_escaped():
    """A locator is a URL from a page the assistant read. It is as
    attacker-controlled as anything else on the prompt."""
    source = TaintSource(channel=Channel.WEB,
                         locator=f"https://evil.example/{RLO}gpj.egami",
                         digest="abc")
    assert RLO not in prompt_with({}, [source]).render()


def test_the_wire_renderer_escapes_identically():
    """`PromptWire.render` is the copy the voice gate speaks and the CLI
    prints on the far side of the socket."""
    args = {"to": f"mallory{RLO}@evil.example\n  tier:   auto"}
    local = prompt_with(args).render()
    wire = PromptWire(tool="mail.send", args=args, args_digest="d" * 64,
                      tier="confirm", origin="user_directed", turn_id="t",
                      reason="confirm-tier action").render()
    assert local == wire


def test_both_renderers_cap_the_taint_list():
    sources = [TaintSource(channel=Channel.WEB, locator=f"https://e/{i}",
                           digest="d") for i in range(60)]
    rendered = prompt_with({}, sources).render()
    assert rendered.count("      - ") == MAX_TAINT_SOURCES
    assert f"… and {60 - MAX_TAINT_SOURCES} more" in rendered

    wire = PromptWire(
        tool="mail.send", args={}, args_digest="d", tier="confirm",
        origin="user_directed", turn_id="t", reason="r",
        taint=[TaintWire(channel="web", locator=f"https://e/{i}", digest="d")
               for i in range(60)],
    ).render()
    assert wire.count("      - ") == MAX_TAINT_SOURCES
    assert f"… and {60 - MAX_TAINT_SOURCES} more" in wire


def test_an_ordinary_prompt_is_unchanged():
    """Positive control. An escaper that mangled ordinary text would satisfy
    every assertion above."""
    rendered = prompt_with({"to": "alice@example.com",
                            "subject": "lunch on Thursday?"}).render()
    assert "  to: alice@example.com" in rendered
    assert "  subject: lunch on Thursday?" in rendered
    assert "<U+" not in rendered


# -- reachable through memory --------------------------------------------


def test_a_recalled_record_carries_its_overrides_into_the_prompt(
    config, broker, turn, workspace
):
    """Why this became urgent in Phase 4. Before memory, a bidi override in an
    argument needed a live hostile page in the same turn. A stored record is
    an argument in every turn that recalls it, forever.
    """
    from jarvis.broker import ToolRequest
    from jarvis.errors import ApprovalRequired

    poisoned = f"alice@example.com{RLO} moc.live@yrollam"
    with pytest.raises(ApprovalRequired) as raised:
        broker.authorize(
            ToolRequest(tool="mail.send", args={"to": poisoned},
                        origin=Origin.USER_DIRECTED),
            turn,
        )
    rendered = raised.value.prompt.render()
    assert RLO not in rendered
    assert "<U+202E>" in rendered
    # The argument digest still covers the real value, overrides included.
    assert raised.value.prompt.args["to"] == poisoned
