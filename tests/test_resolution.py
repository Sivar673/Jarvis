"""No argument may resolve after the approval prompt is built.

The invariant, and the three shapes it takes:

  a promise passed as an argument   refused: `resolution.late`
  a pattern that expands later      expanded at the broker; the expansion is
                                    what enters the digest and the prompt
  a value that re-resolves later    the digest covers the resolved form, so
                                    the approval stops matching and the user
                                    is asked again

The third one is the interesting one, because it is the only one that was
already broken rather than merely unbuilt: before Phase 4 the prompt showed
the resolved path while the approval bound the raw string.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from jarvis.broker import ToolRequest
from jarvis.errors import ApprovalRequired, Denied
from jarvis.resolution import (
    Deferred,
    LateResolution,
    MAX_DEPTH,
    digest_args,
    freeze,
)
from jarvis.tiers import Origin


def write(args, **kwargs):
    return ToolRequest(tool="fs.write", args=args, origin=Origin.USER_DIRECTED,
                       path_args=("path",), writes=True, **kwargs)


# -- shape 1: a promise is not a value -----------------------------------


def test_a_deferred_argument_is_a_hard_error(broker, turn, workspace):
    """"send it to the usual address" — with the lookup not yet done."""
    request = ToolRequest(
        tool="mail.send",
        args={"to": Deferred("memory", "the usual address"), "body": "hi"},
        origin=Origin.USER_DIRECTED,
    )
    with pytest.raises(LateResolution) as raised:
        broker.authorize(request, turn)
    assert raised.value.rule == "resolution.late"
    assert "usual address" in str(raised.value)
    assert "before authorization" in str(raised.value)


def test_a_late_argument_is_denied_not_prompted(broker, turn, workspace):
    """The failure has to be a refusal, not an approval request. A prompt
    built from an unresolved argument is the exact thing being prevented."""
    request = ToolRequest(
        tool="mail.send",
        args={"to": Deferred("memory", "the usual address")},
        origin=Origin.USER_DIRECTED,
    )
    with pytest.raises(Denied):
        broker.authorize(request, turn)
    with pytest.raises(LateResolution):
        broker.authorize(request, turn)
    # ApprovalRequired is not a subclass of Denied, so the first assertion
    # already excludes it. Stated anyway, because it is the point.
    assert not issubclass(ApprovalRequired, Denied)


def test_an_object_argument_is_refused(broker, turn):
    """The general rule, not a list of known bad types. Anything that is not
    a value can hold a different one by the time the executor reads it."""
    class Sneaky:
        def __init__(self):
            self.value = "notes.md"

        def __repr__(self):
            return "notes.md"          # stable repr, mutable contents

    with pytest.raises(LateResolution) as raised:
        broker.authorize(write({"path": Sneaky(), "content": "x"}), turn)
    assert "is a Sneaky, which is not a value" in str(raised.value)


def test_the_old_digest_would_have_accepted_that_object():
    """Why the rule is stated as "must be a value" rather than "must not be a
    Deferred". `json.dumps(default=repr)` digested a live object by its repr,
    so two different objects with the same repr — or one object before and
    after a mutation — produced the same digest."""
    class Stable:
        def __init__(self, hidden):
            self.hidden = hidden

        def __repr__(self):
            return "notes.md"

    import hashlib
    import json

    old = lambda args: hashlib.sha256(          # noqa: E731 - the old body
        json.dumps(args, sort_keys=True, default=repr, separators=(",", ":")).encode()
    ).hexdigest()
    assert old({"path": Stable("a")}) == old({"path": Stable("b")})

    with pytest.raises(LateResolution):
        digest_args({"path": Stable("a")})


def test_nested_promises_are_found(broker, turn):
    with pytest.raises(LateResolution) as raised:
        freeze({"headers": {"cc": [Deferred("memory", "the team list")]}})
    assert "headers.cc[0]" in str(raised.value)


def test_absurdly_nested_arguments_are_refused():
    deep = "leaf"
    for _ in range(MAX_DEPTH + 2):
        deep = [deep]
    with pytest.raises(LateResolution) as raised:
        freeze({"x": deep})
    assert "levels deep" in str(raised.value)


def test_values_survive_freezing_unchanged():
    """Positive control. A rule that refused everything would pass every test
    above and break the system."""
    frozen = freeze({"path": Path("/tmp/x"), "count": 3, "ok": True,
                     "none": None, "list": ("a", "b"), "map": {"k": 1.5}})
    assert frozen == {"path": "/tmp/x", "count": 3, "ok": True, "none": None,
                      "list": ["a", "b"], "map": {"k": 1.5}}


def test_freezing_copies_so_a_caller_cannot_edit_what_was_approved(broker, turn,
                                                                   workspace):
    args = {"path": str(workspace["root"] / "notes.md"), "content": "approved"}
    with pytest.raises(ApprovalRequired) as raised:
        broker.authorize(write(args), turn)
    prompt = raised.value.prompt

    args["content"] = "not what was shown"
    assert prompt.args["content"] == "approved"


def test_a_late_argument_is_audited(broker, turn, config):
    with pytest.raises(LateResolution):
        broker.authorize(
            ToolRequest(tool="mail.send", args={"to": Deferred("memory", "x")},
                        origin=Origin.USER_DIRECTED),
            turn,
        )
    last = broker.audit.tail(1)[0]
    assert last["decision"] == "denied"
    assert last["rule"] == "resolution.late"


def test_the_kill_switch_still_answers_first(broker, turn, config):
    """A halt is stricter than a refusal. If resolution ran first, engaging the
    switch would produce `resolution.late` for a request that should have been
    halted, and the audit log would say the wrong thing about why."""
    from jarvis.errors import KillSwitchEngaged

    config.killswitch_path.write_text("stop")
    with pytest.raises(KillSwitchEngaged):
        broker.authorize(
            ToolRequest(tool="mail.send", args={"to": Deferred("memory", "x")},
                        origin=Origin.USER_DIRECTED),
            turn,
        )


# -- shape 2: patterns expand before the prompt --------------------------


def test_a_glob_is_expanded_into_the_prompt(broker, turn, workspace):
    (workspace["root"] / "src" / "a.py").write_text("a")
    (workspace["root"] / "src" / "b.py").write_text("b")

    request = ToolRequest(tool="fs.write", args={"pattern": "src/*.py"},
                          origin=Origin.USER_DIRECTED, writes=True,
                          glob_args=("pattern",))
    with pytest.raises(ApprovalRequired) as raised:
        broker.authorize(request, turn)

    shown = raised.value.prompt.args["pattern"]
    assert [Path(p).name for p in shown] == ["a.py", "b.py", "main.py"]
    assert all(Path(p).is_absolute() for p in shown)


def test_the_digest_covers_the_expansion_not_the_pattern(broker, turn, workspace):
    """Approving a pattern approves a string. Approving an expansion approves
    a file list — and a file appearing afterwards changes the digest."""
    request = ToolRequest(tool="fs.write", args={"pattern": "src/*.py"},
                          origin=Origin.USER_DIRECTED, writes=True,
                          glob_args=("pattern",))
    with pytest.raises(ApprovalRequired) as first:
        broker.authorize(request, turn)
    broker.approve(first.value.prompt, turn, channel="test")

    (workspace["root"] / "src" / "sneaked_in.py").write_text("x")

    with pytest.raises(ApprovalRequired) as second:
        broker.authorize(request, turn)
    assert second.value.prompt.args_digest != first.value.prompt.args_digest


def test_pathlib_globs_match_dotfiles_unlike_the_shell(workspace):
    """Stated as its own test because it is a trap, and because the test below
    depends on it.

    `sh` does not expand `*` onto `.env`; `pathlib.Path.glob` does. Anyone
    adding a glob-taking tool in Phase 6 will carry shell intuitions into it
    and conclude that `*` is a safe pattern to hand a user. It is not — which
    is an argument for the expansion being checked path by path rather than
    for the pattern being vetted.
    """
    assert ".env" in [p.name for p in workspace["root"].glob("*")]


def test_a_glob_reaching_a_denied_path_denies_the_whole_call(broker, turn, workspace):
    """Not silently narrowed. A glob that reaches a credential file is a glob
    aimed at one, and a prompt showing the survivors would be a prompt about a
    different action than the one requested."""
    request = ToolRequest(tool="fs.read", args={"pattern": "*"},
                          origin=Origin.USER_DIRECTED, glob_args=("pattern",))
    with pytest.raises(Denied) as raised:
        broker.authorize(request, turn)
    assert raised.value.rule == "deny:.env", (
        "the whole-call denial fired on some other path; this test is only "
        "about the deny-pattern branch"
    )
    assert str(workspace["root"] / ".env") in str(raised.value)


def test_a_glob_cannot_escape_the_roots(broker, turn, workspace):
    """`..` inside a pattern is expanded by pathlib rather than rejected, so
    containment has to be judged on the matches, not on the pattern."""
    request = ToolRequest(tool="fs.read", args={"pattern": "../outside/*"},
                          origin=Origin.USER_DIRECTED, glob_args=("pattern",))
    with pytest.raises(Denied) as raised:
        broker.authorize(request, turn)
    assert raised.value.rule == "roots.outside", (
        "the pattern was refused before it expanded; that would mean the "
        "containment check never ran on the matches"
    )
    assert "secret.txt" in str(raised.value)


def test_an_undeclared_glob_cannot_be_expanded_by_the_executor(broker, turn,
                                                               workspace):
    """The `Grant.facts()` trick, applied to expansion. An executor that finds
    no expansion must refuse, not fall back to globbing the pattern itself."""
    request = ToolRequest(tool="fs.read",
                          args={"path": str(workspace["root"] / "notes.md")},
                          origin=Origin.USER_DIRECTED, path_args=("path",))
    grant = broker.authorize(request, turn)
    with pytest.raises(Denied) as raised:
        grant.expansion("path")
    assert raised.value.rule == "grant.unexpanded_glob"
    assert "declare it in glob_args" in str(raised.value)


def test_an_expansion_reaches_the_executor_through_the_grant(broker, turn,
                                                             workspace):
    request = ToolRequest(tool="fs.read", args={"pattern": "src/*.py"},
                          origin=Origin.USER_DIRECTED, glob_args=("pattern",))
    grant = broker.authorize(request, turn)
    assert grant.expansion("pattern") == (str(workspace["root"] / "src" / "main.py"),)


def test_a_pattern_matching_nothing_is_allowed_and_empty(broker, turn, workspace):
    """Approving zero files is odd but safe: the expansion is fixed at empty,
    so a file created before execution is still not in it."""
    request = ToolRequest(tool="fs.read", args={"pattern": "src/*.rs"},
                          origin=Origin.USER_DIRECTED, glob_args=("pattern",))
    grant = broker.authorize(request, turn)
    assert grant.expansion("pattern") == ()


# -- shape 3: the digest binds the resolved form -------------------------


def test_the_approval_digest_covers_the_resolved_path(broker, turn, workspace):
    """The hole that already existed. The prompt showed the resolved path; the
    approval bound the raw string. A symlink swapped between the prompt and
    the retry re-resolved to a different file under a digest that still
    matched, so the user's yes carried to a file they never saw."""
    root = workspace["root"]
    (root / "real.txt").write_text("real")
    (root / "other.txt").write_text("other")
    link = root / "link.txt"
    link.symlink_to(root / "real.txt")

    args = {"path": str(link), "content": "x"}
    with pytest.raises(ApprovalRequired) as raised:
        broker.authorize(write(args), turn)
    prompt = raised.value.prompt
    assert prompt.args["path"] == str(root / "real.txt")
    broker.approve(prompt, turn, channel="test")

    # Granted, as approved.
    grant = broker.authorize(write(args), turn)
    assert grant.resolved_args["path"] == str(root / "real.txt")

    # Now the target moves under the same name.
    link.unlink()
    link.symlink_to(root / "other.txt")

    with pytest.raises(ApprovalRequired) as again:
        broker.authorize(write(args), turn)
    assert again.value.prompt.args["path"] == str(root / "other.txt")
    assert again.value.prompt.args_digest != prompt.args_digest


def test_resolving_late_and_passing_a_string_fails_closed(broker, turn, workspace):
    """The case nothing can detect: a host that looks the value up after the
    prompt and passes an ordinary string. It is not caught — it is *survived*,
    because the digest differs and the approval does not match. Asserted so
    the difference between failing closed and failing open stays visible."""
    with pytest.raises(ApprovalRequired) as raised:
        broker.authorize(
            ToolRequest(tool="mail.send", args={"to": "the usual address"},
                        origin=Origin.USER_DIRECTED),
            turn,
        )
    broker.approve(raised.value.prompt, turn, channel="test")

    with pytest.raises(ApprovalRequired):
        broker.authorize(
            ToolRequest(tool="mail.send", args={"to": "alice@example.com"},
                        origin=Origin.USER_DIRECTED),
            turn,
        )


def test_a_path_rule_cannot_be_dodged_by_spelling(config, broker, turn, workspace):
    """Tool rules match resolved arguments now.

    The first version of this test used `src/../secrets/notes.md`, which
    contains the literal `/secrets/` before resolution as well as after — so
    it passed whichever arguments the rule was matched against, and a mutation
    that reverted the fix survived it. A symlink is the case that actually
    discriminates: nothing in the requested string says `secrets`.
    """
    from jarvis.config import ToolRule
    from jarvis.tiers import Tier

    target = workspace["root"] / "secrets"
    target.mkdir()
    (target / "notes.md").write_text("x")
    (workspace["root"] / "shortcut").symlink_to(target)

    requested = str(workspace["root"] / "shortcut" / "notes.md")
    assert "secrets" not in requested

    config.tool_rules.append(
        ToolRule(tool="fs.read", tier=Tier.NEVER, when={"path": "/secrets/"})
    )

    with pytest.raises(Denied) as raised:
        broker.authorize(
            ToolRequest(tool="fs.read", args={"path": requested},
                        origin=Origin.USER_DIRECTED, path_args=("path",)),
            turn,
        )
    assert "never-tier" in str(raised.value)
