"""Standing grants are scoped to an attended session, not to the process.

Claim under test: a grant issued while a human was present is invisible to a
turn with no human present — and, more strongly, does not exist any more
after such a turn arrives. Phase 1 only *hid* grants from unattended turns;
attended → background → attended handed them straight back.

Note what these tests do NOT rely on: `requires_fresh_approval`. That
predicate already blocks background turns, which means a test that only
asserts "background turn gets a prompt" passes for two independent reasons
and proves nothing about this change. Every test below either checks the
session state directly or checks a turn that is attended and clean, where the
predicate is False and the session gate is the only thing that can refuse.
"""

from __future__ import annotations

import time

import pytest

from jarvis.broker import ToolRequest
from jarvis.errors import ApprovalRequired, Denied
from jarvis.device import host
from jarvis.provenance import TurnContext
from jarvis.standing import ATTENTION_IDLE_SECONDS, StandingGrants
from jarvis.tiers import Origin


@pytest.fixture
def granted(broker, workspace):
    broker.standing.add(
        "fs.write", reason="user: stop asking for src writes",
        path_prefix=workspace["root"],
    )
    return broker


def write(path, origin=Origin.USER_DIRECTED, **kw):
    return ToolRequest(
        tool="fs.write", args={"path": str(path), "content": "x"},
        origin=origin, path_args=("path",), writes=True, **kw,
    )


def attended():
    return TurnContext(user_present=True, device=host())


# -- the required property -----------------------------------------------


def test_a_grant_issued_while_attended_is_invisible_to_an_unattended_turn(
    granted, turn, workspace
):
    """The headline. The grant demonstrably works first, so its later
    absence cannot be explained by it never having existed."""
    target = workspace["root"] / "src" / "main.py"
    assert granted.authorize(write(target), turn).tier.value == "confirm"
    assert granted.standing.active(), "grant is live in the attended session"

    unattended = TurnContext(user_present=False, device=host())
    with pytest.raises(ApprovalRequired):
        granted.authorize(write(target, origin=Origin.USER_DIRECTED), unattended)

    assert granted.standing.find(
        "fs.write", target, unattended, Origin.USER_DIRECTED, False
    ) is None


def test_the_unattended_turn_destroys_the_grant_rather_than_hiding_it(
    granted, turn, workspace
):
    """Hiding is not revocation.

    Under Phase 1 this test fails: the background turn was refused by
    `requires_fresh_approval`, the grant object survived, and the next
    attended turn used it. The second half is the whole point of the change.
    """
    target = workspace["root"] / "src" / "main.py"
    assert granted.authorize(write(target), turn).tier.value == "confirm"

    with pytest.raises(ApprovalRequired):
        granted.authorize(write(target), TurnContext(user_present=False, device=host()))

    assert granted.standing.active() == []
    assert not granted.standing.attended

    # A fully attended, clean, user-directed turn — every condition Phase 1
    # checked is satisfied — and it still gets a prompt.
    back = attended()
    with pytest.raises(ApprovalRequired):
        granted.authorize(write(target), back)


def test_detaching_is_a_one_way_latch(granted, workspace):
    granted.standing.attach(TurnContext(user_present=False, device=host()))
    assert not granted.standing.attended
    for _ in range(3):
        granted.standing.attach(attended())
    assert not granted.standing.attended
    assert granted.standing.active() == []


def test_a_detached_session_cannot_re_grant(granted, workspace):
    """Closes the obvious repair: the background turn revoked it, so just
    add it again."""
    granted.standing.attach(TurnContext(user_present=False, device=host()))
    with pytest.raises(Denied, match="no longer attended"):
        granted.standing.add("fs.write", reason="re-granting myself",
                             path_prefix=workspace["root"])


def test_an_auto_tier_read_by_an_unattended_turn_still_trips_the_latch(
    granted, workspace
):
    """`attach` must run ahead of the tier dispatch, not inside the confirm
    branch. A background turn that only reads is still evidence nobody is
    at the keyboard."""
    granted.authorize(
        ToolRequest(
            tool="fs.read", args={"path": str(workspace["root"] / "notes.md")},
            origin=Origin.BACKGROUND, path_args=("path",),
        ),
        TurnContext(user_present=False, device=host()),
    )
    assert granted.standing.active() == []


# -- session membership --------------------------------------------------


def test_a_turn_from_another_session_cannot_use_the_grant(granted, turn, workspace):
    """Attended, clean, user-directed — so `requires_fresh_approval` is False
    and session membership is the only thing that can refuse."""
    target = workspace["root"] / "src" / "main.py"
    assert granted.authorize(write(target), turn).tier.value == "confirm"

    foreign = TurnContext(user_present=True, device=host(), session_id="some-other-session")
    assert not foreign.requires_fresh_approval(Origin.USER_DIRECTED, False)
    with pytest.raises(ApprovalRequired):
        granted.authorize(write(target), foreign)
    # And it did not detach the session — a foreign turn is not absence.
    assert granted.standing.attended
    assert granted.authorize(write(target), turn).tier.value == "confirm"


def test_an_unadopted_turn_holds_no_membership(granted, workspace):
    """Calling `find` directly, without `attach` having adopted the turn.

    This is the defence-in-depth half: a future caller that reaches `find`
    without going through `attach` still gets nothing.
    """
    orphan = TurnContext(user_present=True, device=host())
    assert orphan.session_id is None
    assert granted.standing.find(
        "fs.write", workspace["root"] / "src" / "main.py",
        orphan, Origin.USER_DIRECTED, False,
    ) is None


def test_attach_adopts_an_attended_turn_once(granted, workspace):
    """Adoption stamps (session, device), not just session.

    Phase 4 Step 3 made session identity a pair. Two devices in one session
    hold two different memberships, which is how a standing grant made at the
    laptop becomes invisible to a phone turn without a second gate beside the
    membership check."""
    first = attended()
    granted.standing.attach(first)
    assert first.session_id == granted.standing.member_id(first.device)
    assert first.session_id.startswith(granted.standing.session_id + "@")

    # A turn that already names a session is not re-stamped, so a turn cannot
    # be laundered into a session it was not part of.
    other = TurnContext(user_present=True, device=host(), session_id="elsewhere")
    granted.standing.attach(other)
    assert other.session_id == "elsewhere"


# -- idle ----------------------------------------------------------------


def test_an_idle_session_detaches_without_any_unattended_turn(
    granted, turn, workspace
):
    """The case no per-turn check can see: you walked away and nothing ran,
    so no unattended turn ever arrived to trip the latch."""
    target = workspace["root"] / "src" / "main.py"
    assert granted.authorize(write(target), turn).tier.value == "confirm"

    granted.standing._last_attended = time.time() - (ATTENTION_IDLE_SECONDS + 1)

    with pytest.raises(ApprovalRequired):
        granted.authorize(write(target), attended())
    assert granted.standing.active() == []
    assert "no attended turn for" in granted.standing.detached_reason


def test_activity_refreshes_attendance(granted, turn, workspace):
    """Control for the test above: attendance is not a fixed deadline from
    the moment of granting, or the idle test would pass trivially."""
    target = workspace["root"] / "src" / "main.py"
    granted.standing._last_attended = time.time() - (ATTENTION_IDLE_SECONDS - 5)
    assert granted.authorize(write(target), turn).tier.value == "confirm"
    assert time.time() - granted.standing._last_attended < 1.0
    assert granted.authorize(write(target), turn).tier.value == "confirm"


# -- explicit end --------------------------------------------------------


def test_ending_the_session_revokes(granted, workspace):
    assert granted.standing.active()
    granted.standing.end()
    assert granted.standing.active() == []
    assert not granted.standing.attended


def test_a_new_session_starts_empty(granted, workspace):
    """Process lifetime is not grant lifetime: a second session in the same
    interpreter inherits nothing."""
    granted.standing.end()
    fresh = StandingGrants()
    assert fresh.active() == []
    assert fresh.attended
    assert fresh.session_id != granted.standing.session_id


# -- audit ---------------------------------------------------------------


def test_detaching_is_audited(granted, config, workspace):
    import json

    with pytest.raises(ApprovalRequired):
        granted.authorize(
            write(workspace["root"] / "src" / "main.py"),
            TurnContext(user_present=False, device=host()),
        )
    records = [json.loads(line) for line in config.audit_path.read_text().splitlines()]
    detach = [r for r in records if r["event"] == "session_detached"]
    assert len(detach) == 1
    assert "no user present" in detach[0]["reason"]
    assert "1 standing grant(s) revoked" in detach[0]["reason"]
