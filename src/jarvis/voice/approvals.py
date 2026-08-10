"""Approving a confirm-tier action by voice, which is the risky path.

Typing "y" is a deliberate act by a person at a keyboard. Saying "yes" is not
comparable, and treating it as if it were is how a voice assistant sends an
email it was never asked to send. Four things are different about the voice
channel and each one needs its own answer:

  the token is cheap        "yes", "yeah", "sure", "do it", "okay" all occur
                            constantly in ordinary speech. A recogniser
                            listening for affirmation will find one.

  the channel is shared     anyone within earshot can speak, including a
                            television. There is no session, no cursor, no
                            physical possession of an input device.

  the transcript is a guess Whisper returns its best guess, always, with no
                            obligation to be right. On a half-heard syllable
                            it will confidently emit a short common word —
                            and "yes" is the most common short word there is.

  the assistant has a mouth this is the one people miss. The prompt is spoken
                            aloud through a speaker the microphone can hear.
                            If the prompt contains the approval phrase, the
                            assistant can approve itself. See ECHO below.

## The token

Not yes/no. A per-prompt random word from a phonetically distinct list, spoken
after the fixed word "confirm": *"To approve, say: confirm PARAGON."*

What each part buys:

  random per prompt   A recording of a previous approval is useless, and an
                      attacker who gets to inject audio cannot prepare the
                      phrase in advance because it did not exist until the
                      prompt was rendered.

  not an affirmation  A user reflexively saying "yes, go ahead" does not
                      approve anything. Consent has to be *deliberate*, and
                      an utterance you cannot produce by accident is the only
                      kind that demonstrates it.

  phonetically distinct  The words are pairwise far apart, asserted by test,
                      so a single mis-recognised phoneme cannot turn one valid
                      token into another.

  multi-syllable      More acoustic evidence than a single phoneme. "Yes" can
                      be produced by a door closing; "paragon" cannot.

## Matching is exact. Deliberately.

No fuzzy matching, no edit-distance tolerance, no "sounds like". Fuzziness
trades false rejects for false accepts, and those costs are not comparable
here: a false reject costs one re-prompt, a false accept executes the action.
Since exactly one token is valid at a time, rejecting a near-miss cannot
confuse token A for token B — it can only make a correct user repeat
themselves, which is cheap and obvious.

## Confidence

The transcript carries the recogniser's own estimate. An approval requires it
to clear `MIN_CONFIDENCE`, which is set well above the threshold used for
ordinary commands, and requires `no_speech_prob` to be low. Below either, the
gate **refuses and re-prompts** — it does not fall back to a looser match, and
it does not approve. There is no branch in this module where a low-confidence
utterance produces an approval.

## ECHO: the assistant approving itself

The prompt is spoken aloud. It contains the token. The microphone hears the
speaker. Without a guard, `speak("...say confirm PARAGON")` is followed
immediately by a transcript reading "confirm paragon", and the action
executes with no human involved at all.

So the gate does not begin listening when it is armed. It begins listening at
`listen_from` — the end of playback plus a tail for the speaker output still
in flight — and any utterance whose audio *began* before that instant is
refused as ECHO regardless of how well it matches. This is the same reasoning
as the wake-word gate in playback.py, applied to a channel where the
consequence is an executed action rather than a spurious turn.

## What voice cannot do at all

  never tier          The broker refuses it for every caller; voice is not
                      special and needs no extra check. Asserted anyway,
                      because "obviously" is how holes get in.

  new standing grants A standing grant converts every future instance of an
                      action into no prompt at all. That is a policy change,
                      not an action, and the whole argument above — that a
                      spoken token is deliberate enough to authorise one
                      thing — does not extend to authorising a class of
                      things indefinitely. This module holds no reference to
                      `StandingGrants`, and `StandingGrants.add` additionally
                      refuses `Authority.VOICE`. Two independent reasons.
"""

from __future__ import annotations

import enum
import re
import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import Callable

from jarvis.approval import ApprovalPrompt
from jarvis.provenance import TurnContext
from jarvis.tiers import Tier

MIN_CONFIDENCE = 0.75
"""Well above what an ordinary command needs. An approval is the one place
where refusing a real user is cheaper than accepting a wrong guess."""

MAX_NO_SPEECH = 0.3
APPROVAL_TTL_SECONDS = 45.0
"""A token spoken a minute later is not an answer to this question."""

ECHO_TAIL_MS = 400
"""Matches playback.GATE_TAIL_MS. Speaker output is still reaching the mic
after the stream reports done."""

MAX_ATTEMPTS = 3

TOKENS: tuple[str, ...] = (
    "paragon", "cobalt", "meridian", "juniper", "falcon", "tundra",
    "obsidian", "lantern", "quasar", "mahogany", "zephyr", "citadel",
    "nautilus", "verbena", "kestrel", "pyramid", "wombat", "saffron",
    "thistle", "octave", "granite", "willow", "banjo", "harbour",
)
"""Phonetically distinct, multi-syllable, and none of them an affirmation.

Pairwise edit distance is asserted in the tests rather than assumed, so
adding a word that is one phoneme from an existing one fails the suite
instead of quietly weakening the channel."""

_NORMALISE = re.compile(r"[^a-z ]+")


class Outcome(enum.Enum):
    APPROVED = "approved"
    LOW_CONFIDENCE = "low_confidence"
    WRONG_TOKEN = "wrong_token"
    ECHO = "echo"
    EXPIRED = "expired"
    NOT_FINAL = "not_final"
    EXHAUSTED = "exhausted"
    NOT_ARMED = "not_armed"

    @property
    def approved(self) -> bool:
        return self is Outcome.APPROVED


@dataclass(frozen=True)
class Utterance:
    """One candidate approval, as heard.

    `began_at` is when the *audio* started, not when transcription finished.
    The echo check needs the former: a transcript that arrives after playback
    ended may still describe audio captured during it.
    """

    text: str
    confidence: float
    began_at: float
    is_final: bool = True
    no_speech_prob: float = 0.0


@dataclass
class Verdict:
    outcome: Outcome
    reason: str
    reprompt: str = ""
    attempts: int = 0


@dataclass
class Pending:
    prompt: ApprovalPrompt
    token: str
    spoken: str
    listen_from: float
    expires_at: float
    attempts: int = 0
    consumed: bool = False
    turn_id: str = ""


def speak_back(prompt: ApprovalPrompt, token: str) -> str:
    """Render the action, with its concrete arguments, plus the token.

    The arguments are read out in full rather than summarised. "Send an email?"
    is not a question anyone can answer — the recipient is the entire decision,
    and a summary that omits it converts an approval into a rubber stamp.
    """
    parts = [f"{_spoken_tool(prompt.tool)}."]
    for key, value in prompt.args.items():
        shown = str(value)
        if len(shown) > 160:
            shown = shown[:160] + ", truncated"
        parts.append(f"{key.replace('_', ' ')}: {shown}.")
    if prompt.taint:
        parts.append(
            "Warning: this turn processed content I did not author, "
            f"from {prompt.taint[0].describe()}. That content may be why "
            "this is being proposed."
        )
    parts.append(f"To approve, say: confirm {token}.")
    return " ".join(parts)


def _spoken_tool(tool: str) -> str:
    return tool.replace(".", " ").replace("_", " ")


def normalise(text: str) -> str:
    return _NORMALISE.sub("", text.strip().casefold()).strip()


class VoiceApprovalGate:
    """Arms an approval, judges the utterance, mints nothing on its own.

    On success it calls `broker.approve(prompt, turn)` — the same method the
    typed path uses — so voice does not get a second, weaker route into the
    permission layer. Everything here is about deciding whether a human said
    the word; the authorisation itself stays where it already was.
    """

    def __init__(
        self,
        broker,
        *,
        min_confidence: float = MIN_CONFIDENCE,
        max_no_speech: float = MAX_NO_SPEECH,
        ttl: float = APPROVAL_TTL_SECONDS,
        max_attempts: int = MAX_ATTEMPTS,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._broker = broker
        self._min_confidence = min_confidence
        self._max_no_speech = max_no_speech
        self._ttl = ttl
        self._max_attempts = max_attempts
        self._clock = clock
        self._pending: Pending | None = None
        self.resolved_elsewhere = threading.Event()
        """Set when another channel answered the prompt this gate is waiting on.

        Without it the voice side keeps listening after the overlay has
        approved, then times out and says "I did not get a clear
        confirmation" — *after the action has already run*. The user is told
        their approval failed while watching its effects. Two channels for one
        question means one of them has to be told when the other answers."""

        self.history: list[Verdict] = []
        # Deliberately absent: any reference to StandingGrants. Voice cannot
        # create one, and the cheapest way to guarantee that is to not have
        # the object. See the module docstring.

    @property
    def pending(self) -> Pending | None:
        return self._pending

    def arm(
        self,
        prompt: ApprovalPrompt,
        turn: TurnContext,
        *,
        speak: Callable[[str], float],
    ) -> Pending:
        """Speak the action and its arguments, then start listening.

        `speak` must return the wall-clock instant at which playback finished;
        the gate will not accept anything captured before that plus a tail.

        There is no way to reach an armed state without speaking: the speaking
        happens *here*, inside `arm`, rather than being something a caller is
        trusted to have done first. A caller cannot arm silently because there
        is no method that arms without calling `speak`.
        """
        if prompt.tier is Tier.NEVER:
            # Unreachable via the broker, which denies never-tier before any
            # prompt exists. Checked anyway: this module should be safe to
            # read on its own, without having to go and confirm what the
            # broker does.
            raise ValueError(
                "never-tier actions are not approvable by any channel; "
                "a prompt should not exist for one"
            )

        token = secrets.choice(TOKENS)
        spoken = speak_back(prompt, token)
        finished_at = speak(spoken)

        now = self._clock()
        self._pending = Pending(
            prompt=prompt,
            token=token,
            spoken=spoken,
            listen_from=max(finished_at, now) + ECHO_TAIL_MS / 1000.0,
            expires_at=now + self._ttl,
            turn_id=turn.turn_id,
        )
        return self._pending

    def offer(self, utterance: Utterance, turn: TurnContext) -> Verdict:
        """Judge one candidate. Approves or refuses; never partially."""
        pending = self._pending

        if pending is None or pending.consumed:
            return self._record(Outcome.NOT_ARMED, "nothing is awaiting approval")

        if not utterance.is_final:
            # A partial is a guess in progress. Approving on one would mean
            # approving on a prefix the recogniser is about to revise.
            return self._record(
                Outcome.NOT_FINAL, "approval requires a final transcript",
                pending=pending, count=False,
            )

        if self._clock() > pending.expires_at:
            self._pending = None
            return self._record(
                Outcome.EXPIRED, "the approval window closed; ask again",
                pending=pending,
            )

        if utterance.began_at < pending.listen_from:
            # Captured while the prompt was still playing, or in its tail.
            # This is the assistant hearing itself say the token.
            return self._record(
                Outcome.ECHO,
                "heard during my own prompt; not counted as an answer",
                pending=pending, count=False,
            )

        # Confidence is checked BEFORE the token is compared. Not for speed —
        # so that there is no code path in which a low-confidence utterance is
        # ever tested against the token and found to match. The refusal cannot
        # depend on the token being wrong.
        if (
            utterance.confidence < self._min_confidence
            or utterance.no_speech_prob > self._max_no_speech
        ):
            return self._record(
                Outcome.LOW_CONFIDENCE,
                f"heard that at {utterance.confidence:.0%} confidence, "
                f"which is not enough to act on",
                pending=pending,
            )

        if normalise(utterance.text) != f"confirm {pending.token}":
            return self._record(
                Outcome.WRONG_TOKEN, "that was not the confirmation phrase",
                pending=pending,
            )

        pending.consumed = True
        self._pending = None
        self._broker.approve(pending.prompt, turn, channel="voice")
        return self._record(Outcome.APPROVED, "approved by voice", pending=pending)

    def _record(
        self, outcome: Outcome, reason: str, *,
        pending: Pending | None = None, count: bool = True,
    ) -> Verdict:
        attempts = 0
        reprompt = ""
        if pending is not None:
            if count and outcome is not Outcome.APPROVED:
                pending.attempts += 1
            attempts = pending.attempts
            if outcome is not Outcome.APPROVED:
                if attempts >= self._max_attempts:
                    self._pending = None
                    outcome = Outcome.EXHAUSTED
                    reason = (
                        f"{attempts} attempts without a clear confirmation; "
                        f"cancelled. Say it again from the start if you meant it."
                    )
                else:
                    reprompt = (
                        f"{reason}. To approve, say: confirm {pending.token}."
                    )
        verdict = Verdict(outcome=outcome, reason=reason, reprompt=reprompt,
                          attempts=attempts)
        self.history.append(verdict)
        return verdict

    def cancel(self) -> None:
        self._pending = None

    def answered_by(self, turn_id: str, args_digest: str, *, channel: str) -> bool:
        """Another channel resolved this prompt. Stop waiting for a spoken one.

        Matched on turn *and* digest, so an approval of some other action does
        not silently satisfy the one being spoken about. Returns True if this
        gate was in fact waiting on that prompt.
        """
        pending = self._pending
        if pending is None:
            return False
        if pending.turn_id != turn_id or pending.token is None:
            return False
        if pending.prompt.args_digest != args_digest:
            return False
        self._pending = None
        self.resolved_elsewhere.set()
        self.history.append(Verdict(
            outcome=Outcome.APPROVED,
            reason=f"answered on the {channel} channel",
        ))
        return True

    # -- the seam --------------------------------------------------------

    def guard(
        self,
        request,
        turn: TurnContext,
        *,
        speak: Callable[[str], float],
        listen: Callable[[], Utterance | None],
    ):
        """Authorize by voice end to end. Returns a Grant, or raises.

        Exists so the ordering is not a caller's responsibility. Assembled by
        hand, the flow has a failure mode that looks fine in review: authorize,
        catch ApprovalRequired, arm, listen, offer — and then *forget to
        re-authorize*, executing on the strength of `Outcome.APPROVED` instead
        of on a Grant. That skips the kill switch, the path checks and the
        tier dispatch, every one of which can have changed while the user was
        being asked.

        Here the only value returned is a Grant, and the only way to get one
        is the second `authorize` call. There is no branch that returns
        success without it.
        """
        from jarvis.errors import ApprovalRequired

        try:
            return self._broker.authorize(request, turn)
        except ApprovalRequired as needed:
            prompt = needed.prompt

        self.resolved_elsewhere.clear()
        self.arm(prompt, turn, speak=speak)
        while True:
            if self._pending is None:
                # Another channel answered while we were arming. Fall through
                # to re-authorize: if they approved, the broker knows.
                break
            utterance = listen()
            if self._pending is None:
                break
            if utterance is None:
                self.cancel()
                raise ApprovalRequired(prompt)
            verdict = self.offer(utterance, turn)
            if verdict.outcome is Outcome.APPROVED:
                break
            if verdict.reprompt:
                speak(verdict.reprompt)
            elif verdict.outcome in (Outcome.EXHAUSTED, Outcome.EXPIRED):
                speak(verdict.reason)
                raise ApprovalRequired(prompt)

        # Re-authorize. Not a formality: the kill switch may have been engaged
        # while the user was deciding, the file may have moved, and the tier
        # is re-derived from policy rather than remembered from the prompt.
        return self._broker.authorize(request, turn)
