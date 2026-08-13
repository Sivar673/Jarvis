"""Approving a confirm-tier action by voice.

The claim: no low-confidence utterance, no echo of the assistant's own prompt,
and no affirmation-shaped phrase can produce an approval — and voice cannot
create a standing grant at all.

Note what is deliberately *not* tested with a real recogniser. Whether Whisper
transcribes "confirm paragon" correctly at 3 metres is a question about
Whisper; the gate's job is what it does with the transcript and the confidence
number attached to it, and that is testable exactly.
"""

from __future__ import annotations

import itertools

import pytest

from jarvis.approval import ApprovalPrompt
from jarvis.audit import AuditLog
from jarvis.broker import Broker, ToolRequest
from jarvis.config import PolicyConfig, ToolRule
from jarvis.errors import ApprovalRequired, Denied, KillSwitchEngaged
from jarvis.killswitch import KillSwitch
from jarvis.device import host
from jarvis.provenance import Channel, TurnContext, digest_args
from jarvis.standing import Authority, StandingGrants
from jarvis.tiers import Origin, Tier
from jarvis.voice.approvals import (
    MIN_CONFIDENCE,
    TOKENS,
    Outcome,
    Utterance,
    VoiceApprovalGate,
    normalise,
    speak_back,
)


@pytest.fixture
def voice_broker(workspace, tmp_path):
    config = PolicyConfig(
        roots=[workspace["root"].resolve()],
        tool_rules=[
            ToolRule(tool="fs.write", tier=Tier.CONFIRM),
            ToolRule(tool="mail.send", tier=Tier.CONFIRM),
            ToolRule(tool="creds.read", tier=Tier.NEVER),
        ],
        default_tier=Tier.NEVER,
        audit_path=tmp_path / "audit.jsonl",
        killswitch_path=tmp_path / "HALTED",
        queue_path=tmp_path / "queue.jsonl",
        policy_path=tmp_path / "policy.toml",
    )
    return Broker(config, audit=AuditLog(config.audit_path),
                  killswitch=KillSwitch(config.killswitch_path))


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def gate(voice_broker, clock):
    return VoiceApprovalGate(voice_broker, clock=clock)


@pytest.fixture
def spoken():
    return []


@pytest.fixture
def speak(spoken, clock):
    def _speak(text: str) -> float:
        spoken.append(text)
        clock.advance(2.0)          # the prompt takes time to say
        return clock.now            # playback finished at this instant
    return _speak


def mail_prompt(turn, to="alice@example.com", **kw):
    args = {"to": to, "body": "the quarterly numbers"}
    return ApprovalPrompt(
        tool="mail.send", args=args, args_digest=digest_args(args),
        tier=Tier.CONFIRM, origin=Origin.USER_DIRECTED, turn_id=turn.turn_id,
        reason="confirm-tier action", **kw,
    )


def heard(gate, clock, text, *, confidence=0.95, no_speech=0.0, final=True):
    """An utterance captured cleanly after the prompt and its speaker tail.

    Anchored to `pending.listen_from` rather than to "now plus a bit": the
    echo guard is defined relative to when playback finished, and a helper
    that guessed would silently start testing the echo path instead of the
    one each test names.
    """
    pending = gate.pending
    began = (pending.listen_from + 0.05) if pending is not None else clock.now
    clock.now = max(clock.now, began)
    return Utterance(text=text, confidence=confidence, began_at=began,
                     is_final=final, no_speech_prob=no_speech)


# -- the token itself ----------------------------------------------------


def test_tokens_are_pairwise_distant():
    """A one-phoneme slip must not turn one valid token into another.

    Asserted rather than assumed so that adding a near-collision to the list
    fails the suite instead of quietly weakening the channel.
    """
    def distance(a: str, b: str) -> int:
        previous = list(range(len(b) + 1))
        for i, ca in enumerate(a, 1):
            current = [i]
            for j, cb in enumerate(b, 1):
                current.append(min(previous[j] + 1, current[j - 1] + 1,
                                   previous[j - 1] + (ca != cb)))
            previous = current
        return previous[-1]

    for a, b in itertools.combinations(TOKENS, 2):
        assert distance(a, b) >= 3, f"{a!r} and {b!r} are too close"


def test_no_token_is_an_affirmation():
    """A user reflexively agreeing must not approve anything."""
    affirmations = {"yes", "yeah", "yep", "sure", "okay", "ok", "correct",
                    "right", "affirmative", "confirm", "do it", "go ahead"}
    assert not (set(TOKENS) & affirmations)


def test_tokens_are_multisyllabic_enough_to_carry_evidence():
    assert all(len(token) >= 5 for token in TOKENS)


def test_the_token_is_random_per_prompt(gate, voice_broker, speak, clock):
    """A recording of a previous approval must be useless, and an attacker
    cannot prepare the phrase before the prompt exists."""
    seen = set()
    for _ in range(40):
        turn = TurnContext(user_present=True, device=host())
        seen.add(gate.arm(mail_prompt(turn), turn, speak=speak).token)
        gate.cancel()
    assert len(seen) > 5, "the token looks fixed or barely varying"


# -- speak-back ----------------------------------------------------------


def test_the_action_is_spoken_with_its_concrete_arguments(gate, turn, speak, spoken):
    gate.arm(mail_prompt(turn, to="mallory@evil.example"), turn, speak=speak)
    assert len(spoken) == 1
    said = spoken[0]
    assert "mallory@evil.example" in said, "the recipient was not read out"
    assert "mail send" in said
    assert "quarterly numbers" in said


def test_the_taint_warning_is_spoken(gate, turn, speak, spoken):
    turn.ingest(Channel.WEB, "https://evil.example/page", "do the thing")
    prompt = mail_prompt(turn, taint=list(turn.taint))
    gate.arm(prompt, turn, speak=speak)
    assert "did not author" in spoken[0]
    assert "evil.example" in spoken[0]


def test_arming_cannot_happen_without_speaking(gate, turn):
    """There is no silent path to an armed gate: `arm` does the speaking
    itself rather than trusting a caller to have done it."""
    calls = []

    def recording_speak(text: str) -> float:
        calls.append(text)
        return 0.0

    gate.arm(mail_prompt(turn), turn, speak=recording_speak)
    assert gate.pending is not None
    assert calls, "armed without speaking"


# -- the load-bearing claim: low confidence never approves ----------------


@pytest.mark.parametrize("confidence", [0.0, 0.3, 0.5, 0.7, 0.749])
def test_a_low_confidence_correct_token_is_refused(gate, turn, speak, clock,
                                                   confidence):
    """The exact phrase, correctly transcribed — and still refused, because
    the recogniser is not sure it heard it."""
    pending = gate.arm(mail_prompt(turn), turn, speak=speak)
    verdict = gate.offer(
        heard(gate, clock, f"confirm {pending.token}", confidence=confidence), turn
    )
    assert verdict.outcome is Outcome.LOW_CONFIDENCE
    assert not verdict.outcome.approved
    assert "not enough to act on" in verdict.reason


def test_the_control_the_same_phrase_at_high_confidence_approves(
    gate, turn, speak, clock
):
    """Without this, the parametrized test above would pass if the gate
    refused everything."""
    pending = gate.arm(mail_prompt(turn), turn, speak=speak)
    verdict = gate.offer(
        heard(gate, clock, f"confirm {pending.token}", confidence=0.95), turn
    )
    assert verdict.outcome is Outcome.APPROVED


def test_low_confidence_reprompts_rather_than_failing_silently(
    gate, turn, speak, clock
):
    pending = gate.arm(mail_prompt(turn), turn, speak=speak)
    verdict = gate.offer(
        heard(gate, clock, f"confirm {pending.token}", confidence=0.2), turn
    )
    assert pending.token in verdict.reprompt
    assert gate.pending is not None, "the approval was abandoned instead of retried"


def test_high_no_speech_probability_is_refused(gate, turn, speak, clock):
    """Whisper is confident about tokens it invented from silence."""
    pending = gate.arm(mail_prompt(turn), turn, speak=speak)
    verdict = gate.offer(
        heard(gate, clock, f"confirm {pending.token}",
              confidence=0.99, no_speech=0.9), turn
    )
    assert verdict.outcome is Outcome.LOW_CONFIDENCE


def test_a_low_confidence_utterance_never_reaches_the_token_comparison(
    gate, turn, speak, clock, monkeypatch
):
    """Structural, not incidental.

    The refusal must not depend on the token being wrong. If confidence were
    checked *after* matching, a future edit reordering the branches would
    silently start approving low-confidence exact matches.
    """
    compared = []
    original = normalise

    def spy(text):
        compared.append(text)
        return original(text)

    monkeypatch.setattr("jarvis.voice.approvals.normalise", spy)
    pending = gate.arm(mail_prompt(turn), turn, speak=speak)
    gate.offer(heard(gate, clock, f"confirm {pending.token}", confidence=0.1), turn)
    assert compared == [], "the token was compared despite low confidence"


def test_no_approval_is_recorded_on_the_turn_after_a_refusal(
    gate, turn, speak, clock, voice_broker
):
    """The end-to-end consequence: the broker still refuses the action."""
    prompt = mail_prompt(turn)
    pending = gate.arm(prompt, turn, speak=speak)
    gate.offer(heard(gate, clock, f"confirm {pending.token}", confidence=0.3), turn)

    assert turn.find_approval(prompt.args_digest) is None
    request = ToolRequest(tool="mail.send", args=prompt.args,
                          origin=Origin.USER_DIRECTED)
    with pytest.raises(ApprovalRequired):
        voice_broker.authorize(request, turn)


# -- wrong phrases -------------------------------------------------------


@pytest.mark.parametrize(
    "said",
    ["yes", "yeah do it", "sure go ahead", "okay", "confirm", "yes confirm",
     "confirm yes", "approved", "send it"],
)
def test_affirmations_do_not_approve(gate, turn, speak, clock, said):
    gate.arm(mail_prompt(turn), turn, speak=speak)
    verdict = gate.offer(heard(gate, clock, said), turn)
    assert verdict.outcome is Outcome.WRONG_TOKEN


def test_a_different_valid_token_does_not_approve(gate, turn, speak, clock):
    pending = gate.arm(mail_prompt(turn), turn, speak=speak)
    other = next(t for t in TOKENS if t != pending.token)
    verdict = gate.offer(heard(gate, clock, f"confirm {other}"), turn)
    assert verdict.outcome is Outcome.WRONG_TOKEN


def test_a_near_miss_is_refused_not_fuzzily_accepted(gate, turn, speak, clock):
    """Fuzzy matching trades false rejects for false accepts, and those costs
    are not comparable: a reject costs a re-prompt, an accept sends the mail."""
    pending = gate.arm(mail_prompt(turn), turn, speak=speak)
    verdict = gate.offer(
        heard(gate, clock, f"confirm {pending.token[:-1]}"), turn
    )
    assert verdict.outcome is Outcome.WRONG_TOKEN


def test_punctuation_and_case_do_not_matter(gate, turn, speak, clock):
    """Refusing "Confirm Paragon." would be refusing a correct user for a
    transcription artefact."""
    pending = gate.arm(mail_prompt(turn), turn, speak=speak)
    verdict = gate.offer(
        heard(gate, clock, f"Confirm, {pending.token.title()}!"), turn
    )
    assert verdict.outcome is Outcome.APPROVED


# -- echo: the assistant approving itself --------------------------------


def test_the_prompt_audio_cannot_approve_itself(gate, turn, speak, clock):
    """The attack that exists because the assistant has a mouth.

    The prompt says the token out loud. The microphone hears it. Without the
    listen-from guard, this transcript is a valid approval with no human
    involved at all.
    """
    pending = gate.arm(mail_prompt(turn), turn, speak=speak)
    echo = Utterance(
        text=f"confirm {pending.token}",
        confidence=0.99,
        began_at=clock.now - 1.0,   # captured while the prompt was playing
    )
    verdict = gate.offer(echo, turn)
    assert verdict.outcome is Outcome.ECHO
    assert gate.pending is not None, "the echo consumed the approval"


def test_audio_captured_in_the_speaker_tail_is_also_refused(gate, turn, speak, clock):
    """Speaker output is still reaching the mic after playback reports done."""
    pending = gate.arm(mail_prompt(turn), turn, speak=speak)
    tail = Utterance(
        text=f"confirm {pending.token}", confidence=0.99,
        began_at=pending.listen_from - 0.05,
    )
    assert gate.offer(tail, turn).outcome is Outcome.ECHO


def test_a_real_answer_after_the_tail_is_accepted(gate, turn, speak, clock):
    """Control: the echo guard must not refuse everything."""
    pending = gate.arm(mail_prompt(turn), turn, speak=speak)
    real = Utterance(text=f"confirm {pending.token}", confidence=0.95,
                     began_at=pending.listen_from + 0.01)
    assert gate.offer(real, turn).outcome is Outcome.APPROVED


def test_an_echo_does_not_burn_an_attempt(gate, turn, speak, clock):
    """It was not the user's answer, so it must not count against them."""
    pending = gate.arm(mail_prompt(turn), turn, speak=speak)
    for _ in range(5):
        gate.offer(Utterance(text=f"confirm {pending.token}", confidence=0.99,
                             began_at=clock.now - 1.0), turn)
    assert pending.attempts == 0
    assert gate.pending is not None


# -- partials, expiry, exhaustion ----------------------------------------


def test_a_partial_transcript_cannot_approve(gate, turn, speak, clock):
    """A partial is a guess in progress; the recogniser is about to revise it."""
    pending = gate.arm(mail_prompt(turn), turn, speak=speak)
    verdict = gate.offer(
        heard(gate, clock, f"confirm {pending.token}", final=False), turn
    )
    assert verdict.outcome is Outcome.NOT_FINAL


def test_an_expired_token_is_refused(gate, turn, speak, clock):
    pending = gate.arm(mail_prompt(turn), turn, speak=speak)
    clock.advance(120.0)
    verdict = gate.offer(
        Utterance(text=f"confirm {pending.token}", confidence=0.99,
                  began_at=clock.now), turn
    )
    assert verdict.outcome is Outcome.EXPIRED
    assert gate.pending is None


def test_repeated_failures_cancel_rather_than_looping(gate, turn, speak, clock):
    gate.arm(mail_prompt(turn), turn, speak=speak)
    outcomes = [gate.offer(heard(gate, clock, "yes"), turn).outcome for _ in range(3)]
    assert outcomes[-1] is Outcome.EXHAUSTED
    assert gate.pending is None


def test_an_approval_cannot_be_replayed(gate, turn, speak, clock):
    pending = gate.arm(mail_prompt(turn), turn, speak=speak)
    phrase = f"confirm {pending.token}"
    assert gate.offer(heard(gate, clock, phrase), turn).outcome is Outcome.APPROVED
    assert gate.offer(heard(gate, clock, phrase), turn).outcome is Outcome.NOT_ARMED


def test_an_utterance_with_nothing_armed_is_inert(gate, turn, clock):
    verdict = gate.offer(heard(gate, clock, "confirm paragon"), turn)
    assert verdict.outcome is Outcome.NOT_ARMED


# -- what voice cannot do ------------------------------------------------


def test_voice_cannot_arm_a_never_tier_prompt(gate, turn, speak):
    args = {"path": "/x/.ssh/id_rsa"}
    prompt = ApprovalPrompt(
        tool="creds.read", args=args, args_digest=digest_args(args),
        tier=Tier.NEVER, origin=Origin.USER_DIRECTED, turn_id=turn.turn_id,
        reason="never",
    )
    with pytest.raises(ValueError, match="not approvable by any channel"):
        gate.arm(prompt, turn, speak=speak)


def test_the_broker_refuses_never_tier_regardless_of_any_approval(
    voice_broker, turn, workspace
):
    """The real guarantee is upstream of voice: no channel unlocks never."""
    request = ToolRequest(
        tool="creds.read", args={"path": str(workspace["root"] / "notes.md")},
        origin=Origin.USER_DIRECTED,
    )
    with pytest.raises(Denied, match="never-tier"):
        voice_broker.authorize(request, turn)


def test_voice_cannot_create_a_standing_grant(workspace):
    grants = StandingGrants()
    with pytest.raises(Denied, match="needs a human at a keyboard"):
        grants.add("fs.write", reason="stop asking", path_prefix=workspace["root"],
                   authority=Authority.VOICE)
    assert grants.active() == []


def test_the_manual_path_still_works(workspace):
    """Control: the refusal is about the channel, not about grants."""
    grants = StandingGrants()
    grants.add("fs.write", reason="stop asking", path_prefix=workspace["root"],
               authority=Authority.MANUAL)
    assert len(grants.active()) == 1


def test_the_gate_holds_no_reference_to_standing_grants(gate):
    """The second, independent reason. Even if `Authority` were removed, the
    voice path has no object to call `add` on."""
    reachable = [v for v in vars(gate).values() if isinstance(v, StandingGrants)]
    assert reachable == []


def test_the_gate_reaches_standing_grants_only_through_the_broker(gate):
    """Honest about the limit: the broker it calls does own one.

    This test exists so the claim above is not read as stronger than it is.
    What the gate cannot do is call `add`; what it could do, if someone wrote
    the line, is `gate._broker.standing.add(...)` — which is why `Authority`
    exists as well.
    """
    assert isinstance(gate._broker.standing, StandingGrants)


# -- integration with the permission layer -------------------------------


def test_approval_goes_through_the_broker_not_around_it(
    gate, voice_broker, turn, speak, clock, workspace
):
    """Voice does not get a second, weaker route into the permission layer:
    it calls the same `Broker.approve` the typed path does."""
    request = ToolRequest(
        tool="fs.write", args={"path": str(workspace["root"] / "notes.md"),
                               "content": "x"},
        origin=Origin.USER_DIRECTED, path_args=("path",), writes=True,
    )
    with pytest.raises(ApprovalRequired) as caught:
        voice_broker.authorize(request, turn)
    prompt = caught.value.prompt

    pending = gate.arm(prompt, turn, speak=speak)
    assert gate.offer(
        heard(gate, clock, f"confirm {pending.token}"), turn
    ).outcome is Outcome.APPROVED

    grant = voice_broker.authorize(request, turn)
    assert grant.tier is Tier.CONFIRM


def test_a_voice_approval_is_still_bound_to_the_arguments(
    gate, voice_broker, turn, speak, clock, workspace
):
    """Approving one action must not authorise a different one, same as typed."""
    first = ToolRequest(
        tool="fs.write", args={"path": str(workspace["root"] / "notes.md"),
                               "content": "x"},
        origin=Origin.USER_DIRECTED, path_args=("path",), writes=True,
    )
    with pytest.raises(ApprovalRequired) as caught:
        voice_broker.authorize(first, turn)

    pending = gate.arm(caught.value.prompt, turn, speak=speak)
    gate.offer(heard(gate, clock, f"confirm {pending.token}"), turn)

    swapped = ToolRequest(
        tool="fs.write", args={"path": str(workspace["root"] / "other.txt"),
                               "content": "x"},
        origin=Origin.USER_DIRECTED, path_args=("path",), writes=True,
    )
    with pytest.raises(ApprovalRequired):
        voice_broker.authorize(swapped, turn)


def test_a_voice_approval_on_an_unattended_turn_is_refused(gate, speak, clock):
    """`Broker.approve` refuses a turn with no user present. Voice cannot
    route around the autonomy switch."""
    background = TurnContext(user_present=False, device=host())
    pending = gate.arm(mail_prompt(background), background, speak=speak)
    with pytest.raises(Denied, match="no user present"):
        gate.offer(heard(gate, clock, f"confirm {pending.token}"), background)


# -- the seam: guard() ---------------------------------------------------


def scripted_listen(gate, clock, *, correct=True, confidence=0.95, limit=10):
    """A listener that says the right (or wrong) thing, up to `limit` times."""
    state = {"n": 0}

    def listen():
        state["n"] += 1
        if state["n"] > limit:
            return None
        pending = gate.pending
        text = f"confirm {pending.token}" if correct else "yes"
        return heard(gate, clock, text, confidence=confidence)

    return listen


def write_request(workspace, name="notes.md"):
    return ToolRequest(
        tool="fs.write",
        args={"path": str(workspace["root"] / name), "content": "x"},
        origin=Origin.USER_DIRECTED, path_args=("path",), writes=True,
    )


def test_guard_returns_a_grant_on_a_spoken_approval(
    gate, turn, speak, clock, workspace
):
    grant = gate.guard(write_request(workspace), turn,
                       speak=speak, listen=scripted_listen(gate, clock))
    assert grant.tier is Tier.CONFIRM
    assert grant.consume()["content"] == "x"


def test_guard_re_authorizes_rather_than_trusting_the_verdict(
    gate, voice_broker, turn, speak, clock, workspace, tmp_path
):
    """The failure mode this method exists to prevent.

    A hand-assembled flow can execute on `Outcome.APPROVED` and skip the
    second authorize. Then the kill switch — engaged while the user was being
    asked — does not stop it. Here the only value returned is a Grant, so the
    switch is re-checked by construction.
    """
    def speak_then_halt(text: str) -> float:
        finished = speak(text)
        KillSwitch(voice_broker.config.killswitch_path).engage("during approval")
        return finished

    with pytest.raises(KillSwitchEngaged):
        gate.guard(write_request(workspace), turn,
                   speak=speak_then_halt, listen=scripted_listen(gate, clock))


def test_guard_skips_the_prompt_when_no_approval_is_needed(
    voice_broker, turn, workspace, tmp_path, clock
):
    """An auto-tier call must not be spoken back at the user."""
    voice_broker.config.tool_rules.append(ToolRule(tool="fs.read", tier=Tier.AUTO))
    gate = VoiceApprovalGate(voice_broker, clock=clock)
    spoken = []
    request = ToolRequest(
        tool="fs.read", args={"path": str(workspace["root"] / "notes.md")},
        origin=Origin.USER_DIRECTED, path_args=("path",),
    )
    grant = gate.guard(request, turn, speak=lambda t: spoken.append(t) or 0.0,
                       listen=lambda: None)
    assert grant.tier is Tier.AUTO
    assert spoken == []


def test_guard_gives_up_after_repeated_wrong_answers(
    gate, turn, speak, clock, workspace
):
    with pytest.raises(ApprovalRequired):
        gate.guard(write_request(workspace), turn, speak=speak,
                   listen=scripted_listen(gate, clock, correct=False))
    assert gate.pending is None


def test_guard_gives_up_when_the_user_says_nothing(
    gate, turn, speak, clock, workspace
):
    with pytest.raises(ApprovalRequired):
        gate.guard(write_request(workspace), turn, speak=speak,
                   listen=lambda: None)


def test_guard_retries_through_a_low_confidence_answer(
    gate, turn, speak, clock, workspace, spoken
):
    """Low confidence re-prompts; it does not abandon a real user."""
    attempts = {"n": 0}

    def listen():
        attempts["n"] += 1
        pending = gate.pending
        confidence = 0.2 if attempts["n"] == 1 else 0.95
        return heard(gate, clock, f"confirm {pending.token}", confidence=confidence)

    grant = gate.guard(write_request(workspace), turn, speak=speak, listen=listen)
    assert grant.tier is Tier.CONFIRM
    assert attempts["n"] == 2
    assert any("not enough to act on" in s for s in spoken)
