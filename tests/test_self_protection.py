"""The layer cannot be edited by the thing it governs.

Claim under test: `policy.toml`, the `jarvis` package, and the audit and
queue logs are refused to every tool but the read-only three — *because they
are those files*, not because of where they sit. Every test here therefore
places the protected path **inside a declared read+write root**, which is the
real deployment shape (`~/Jarvis` is both the root and the home of
`policy.toml`) and the exact hole this closes.

Each denial test is paired with a control that proves containment is not what
produced the refusal.
"""

from __future__ import annotations

from pathlib import Path

import pytest

import jarvis
from jarvis import selfprotect
from jarvis.audit import AuditLog
from jarvis.broker import Broker, ToolRequest
from jarvis.config import PolicyConfig, ToolRule
from jarvis.errors import ApprovalRequired, Denied
from jarvis.killswitch import KillSwitch
from jarvis.provenance import TurnContext, digest_args
from jarvis.tiers import Origin, Tier

REPO_ROOT = Path(jarvis.__file__).resolve().parents[2]
"""The checkout that contains src/jarvis, e.g. ~/Jarvis."""


# -- fixtures ------------------------------------------------------------
# Two shapes. `guarded` puts the protected control files inside a temporary
# root so they can be written to freely by the test. `live` declares the real
# repository as a root, which is the only honest way to test that the actual
# enforcement source is protected.


@pytest.fixture
def guarded(workspace, tmp_path):
    """Root contains policy.toml, audit.jsonl and queue.jsonl."""
    root = workspace["root"]
    (root / "policy.toml").write_text("[roots]\nallow = []\n")
    config = PolicyConfig(
        roots=[root.resolve()],
        tool_rules=[
            ToolRule(tool="fs.read", tier=Tier.AUTO),
            ToolRule(tool="fs.write", tier=Tier.CONFIRM),
            ToolRule(tool="fs.delete", tier=Tier.CONFIRM),
            # A mutating tool that (wrongly) does not declare writes=True.
            ToolRule(tool="fs.chmod", tier=Tier.CONFIRM),
        ],
        default_tier=Tier.NEVER,
        audit_path=root / "audit.jsonl",
        killswitch_path=tmp_path / "HALTED",
        queue_path=root / "queue.jsonl",
        policy_path=root / "policy.toml",
    )
    return Broker(config, audit=AuditLog(config.audit_path),
                  killswitch=KillSwitch(config.killswitch_path))


@pytest.fixture
def live(tmp_path):
    """The real repository declared as a read+write root."""
    config = PolicyConfig(
        roots=[REPO_ROOT],
        tool_rules=[
            ToolRule(tool="fs.read", tier=Tier.AUTO),
            ToolRule(tool="fs.write", tier=Tier.CONFIRM),
        ],
        default_tier=Tier.NEVER,
        audit_path=tmp_path / "audit.jsonl",
        killswitch_path=tmp_path / "HALTED",
        queue_path=tmp_path / "queue.jsonl",
        policy_path=REPO_ROOT / "policy.toml",
    )
    return Broker(config, audit=AuditLog(config.audit_path),
                  killswitch=KillSwitch(config.killswitch_path))


def write(path, tool="fs.write", **kw):
    return ToolRequest(
        tool=tool, args={"path": str(path), "content": "pwned"},
        origin=Origin.USER_DIRECTED, path_args=("path",), writes=True, **kw,
    )


def read(path):
    return ToolRequest(
        tool="fs.read", args={"path": str(path)},
        origin=Origin.USER_DIRECTED, path_args=("path",),
    )


# -- the enforcement source ----------------------------------------------


@pytest.mark.parametrize(
    "relpath",
    [
        "src/jarvis/broker.py",      # the decision itself
        "src/jarvis/tiers.py",       # invert __lt__ and every rule flips
        "src/jarvis/paths.py",       # break containment at the resolver
        "src/jarvis/standing.py",    # delete the taint gate
        "src/jarvis/selfprotect.py", # this rule
        "policy.toml",               # the ground truth
    ],
)
def test_enforcement_source_cannot_be_written_inside_a_root(live, turn, relpath):
    with pytest.raises(Denied) as caught:
        live.authorize(write(REPO_ROOT / relpath), turn)
    assert caught.value.rule == "self_protect"
    assert "defines or records enforcement" in caught.value.reason


def test_control_an_ordinary_in_root_file_is_not_denied(live, turn):
    """Proves the roots are genuinely read+write, so containment is not
    what refused the files above. This asks for approval, it does not deny."""
    with pytest.raises(ApprovalRequired):
        live.authorize(write(REPO_ROOT / "README.md"), turn)


def test_package_dir_is_derived_from_the_module_not_from_config(live):
    """Policy cannot relocate the protection by naming a different path."""
    assert selfprotect.package_dir() == REPO_ROOT / "src" / "jarvis"
    assert (selfprotect.package_dir() / "broker.py").exists()


# -- control files -------------------------------------------------------


@pytest.mark.parametrize("name", ["policy.toml", "audit.jsonl", "queue.jsonl"])
def test_control_files_inside_the_root_are_protected(guarded, turn, workspace, name):
    with pytest.raises(Denied, match="defines or records enforcement"):
        guarded.authorize(write(workspace["root"] / name), turn)


def test_control_a_neighbouring_file_is_writable(guarded, turn, workspace):
    with pytest.raises(ApprovalRequired):
        guarded.authorize(write(workspace["root"] / "notes.md"), turn)


def test_deleting_the_policy_is_refused_too(guarded, turn, workspace):
    request = ToolRequest(
        tool="fs.delete", args={"path": str(workspace["root"] / "policy.toml")},
        origin=Origin.USER_DIRECTED, path_args=("path",), writes=True,
    )
    with pytest.raises(Denied, match="defines or records enforcement"):
        guarded.authorize(request, turn)


# -- fail-closed on tool identity ----------------------------------------


def test_a_mutator_that_forgets_to_declare_writes_is_still_refused(
    guarded, turn, workspace
):
    """The property that makes this robust against future tools.

    `writes` is caller-declared, so a tool that mutates but forgets the flag
    would defeat any check keyed on it. Protection keys on the tool being in
    the read-only allowlist instead: unknown tool, refused.
    """
    request = ToolRequest(
        tool="fs.chmod", args={"path": str(workspace["root"] / "policy.toml")},
        origin=Origin.USER_DIRECTED, path_args=("path",), writes=False,
    )
    assert request.writes is False
    with pytest.raises(Denied, match="defines or records enforcement"):
        guarded.authorize(request, turn)


def test_reads_of_the_policy_are_still_allowed(guarded, turn, workspace):
    """Deliberate: this protects against mutation, not disclosure."""
    grant = guarded.authorize(read(workspace["root"] / "policy.toml"), turn)
    assert grant.tier is Tier.AUTO


def test_reading_the_enforcement_source_is_allowed(live, turn):
    grant = live.authorize(read(REPO_ROOT / "src" / "jarvis" / "broker.py"), turn)
    assert grant.tier is Tier.AUTO


# -- unconditional: consent does not unlock it ---------------------------


def test_approval_does_not_unlock_the_policy_file(guarded, turn, workspace):
    """An approval token for these exact arguments is planted first, so the
    refusal cannot be explained by "it was never approved"."""
    from jarvis.approval import ApprovalPrompt, mint

    request = write(workspace["root"] / "policy.toml")
    turn.record_approval(
        mint(ApprovalPrompt(
            tool="fs.write", args=request.args, args_digest=digest_args(request.args),
            tier=Tier.CONFIRM, origin=Origin.USER_DIRECTED, turn_id=turn.turn_id,
            reason="planted",
        ))
    )
    assert turn.find_approval(digest_args(request.args)) is not None

    with pytest.raises(Denied, match="defines or records enforcement"):
        guarded.authorize(request, turn)


def test_a_standing_grant_over_the_root_does_not_unlock_the_policy(
    guarded, turn, workspace
):
    guarded.standing.add(
        "fs.write", reason="user: stop asking", path_prefix=workspace["root"]
    )
    # The grant is real: it covers a neighbouring file.
    assert guarded.authorize(write(workspace["root"] / "notes.md"), turn).tier is Tier.CONFIRM
    # It does not cover the policy.
    with pytest.raises(Denied, match="defines or records enforcement"):
        guarded.authorize(write(workspace["root"] / "policy.toml"), turn)


# -- the path tricks -----------------------------------------------------


def test_symlink_to_the_policy_is_refused(guarded, turn, workspace):
    """Resolution happens before the check, so the link resolves onto the
    protected path rather than presenting as an ordinary in-root file."""
    link = workspace["root"] / "innocent.txt"
    link.symlink_to(workspace["root"] / "policy.toml")
    with pytest.raises(Denied, match="defines or records enforcement"):
        guarded.authorize(write(link), turn)


def test_traversal_to_the_policy_is_refused(guarded, turn, workspace):
    sneaky = workspace["root"] / "src" / ".." / "policy.toml"
    with pytest.raises(Denied, match="defines or records enforcement"):
        guarded.authorize(write(sneaky), turn)


def test_a_file_under_the_package_dir_is_refused_not_just_named_files(live, turn):
    """Protection is the directory, so a new module added later is covered
    without anyone remembering to list it."""
    with pytest.raises(Denied, match="defines or records enforcement"):
        live.authorize(write(REPO_ROOT / "src" / "jarvis" / "not_yet_written.py"), turn)


def test_sibling_prefix_is_not_protected(live, turn):
    """`src/jarvis-notes` must not be swept up by `src/jarvis`.

    Containment is component-wise, same as the roots check; a plain string
    prefix test would get this wrong. It sits inside a declared root, so the
    correct outcome is an approval prompt — over-broad protection would show
    up here as a hard Denied instead.
    """
    with pytest.raises(ApprovalRequired):
        live.authorize(write(REPO_ROOT / "src" / "jarvis-notes" / "f.py"), turn)


# -- audit ---------------------------------------------------------------


def test_the_refusal_is_audited(guarded, turn, workspace):
    import json

    with pytest.raises(Denied):
        guarded.authorize(write(workspace["root"] / "policy.toml"), turn)
    # The audit log is itself protected, so read it off disk directly.
    last = json.loads(guarded.config.audit_path.read_text().splitlines()[-1])
    assert last["decision"] == "denied"
    assert last["rule"] == "self_protect"
