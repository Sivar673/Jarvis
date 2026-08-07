"""The three executors: the Grant contract, and the TOCTOU close.

Two claims here.

**Executors take a Grant, never a request.** Checked structurally (a body's
signature is `(grant)`, enforced at registration — see
test_ingest_chokepoint.py) and behaviourally: the raw user string never
reaches the executor, so a path the broker rewrote during resolution is the
one that gets opened.

**The open is the path that was checked.** Phase 1's paths.py explicitly
declined to claim TOCTOU safety and left `ResolvedPath.tail_exists` for this
layer. The tests below race the filesystem between check and open, in both
directions, and assert refusal rather than "it happened to be fine".
"""

from __future__ import annotations

import os
import time

import pytest

from jarvis.audit import AuditLog
from jarvis.broker import Broker, Grant, ToolRequest, _MINT
from jarvis.config import PolicyConfig, ToolRule
from jarvis.errors import Denied
from jarvis.killswitch import KillSwitch
from jarvis.paths import ResolvedPath
from jarvis.servers import fs, safeio, shell
from jarvis.servers.safeio import UnsafePath
from jarvis.tiers import Origin, Tier


@pytest.fixture
def exec_broker(workspace, tmp_path):
    config = PolicyConfig(
        roots=[workspace["root"].resolve()],
        read_only_roots=[workspace["readonly"].resolve()],
        tool_rules=[
            ToolRule(tool="fs.read", tier=Tier.AUTO),
            # Auto so the tests exercise the executor rather than the prompt;
            # the confirm path is covered exhaustively in the boundary tests.
            ToolRule(tool="fs.write", tier=Tier.AUTO),
            ToolRule(tool="shell.run", tier=Tier.AUTO),
            ToolRule(tool="shell.run", tier=Tier.NEVER, when={"command": "curl"}),
        ],
        default_tier=Tier.NEVER,
        audit_path=tmp_path / "audit.jsonl",
        killswitch_path=tmp_path / "HALTED",
        queue_path=tmp_path / "queue.jsonl",
        policy_path=tmp_path / "policy.toml",
    )
    return Broker(config, audit=AuditLog(config.audit_path),
                  killswitch=KillSwitch(config.killswitch_path))


@pytest.fixture
def files(exec_broker):
    return fs.build(exec_broker)


@pytest.fixture
def sh(exec_broker):
    return shell.build(exec_broker)


def call(server, name, args, turn):
    return server.dispatch(name, args, turn, origin=Origin.USER_DIRECTED)


# -- the Grant contract --------------------------------------------------


def test_a_grant_cannot_be_constructed_outside_the_broker():
    with pytest.raises(Denied, match="not constructible outside"):
        Grant(
            grant_id="forged", tool="fs.write", resolved_args={"path": "/etc/passwd"},
            tier=Tier.AUTO, rule="mine", turn_id="t",
            issued_at=time.time(), expires_at=time.time() + 60,
        )


def test_the_broker_can(exec_broker, turn, workspace):
    grant = exec_broker.authorize(
        ToolRequest(tool="fs.read", args={"path": str(workspace["root"] / "notes.md")},
                    origin=Origin.USER_DIRECTED, path_args=("path",)),
        turn,
    )
    assert grant._mint is _MINT


def test_the_executor_opens_the_resolved_path_not_the_raw_string(
    files, turn, workspace
):
    """The raw argument traverses out of a subdirectory; the executor must use
    what the resolver produced, not what the caller typed."""
    (workspace["root"] / "src" / "deep").mkdir()
    target = workspace["root"] / "notes.md"
    raw = str(workspace["root"] / "src" / "deep" / ".." / ".." / "notes.md")

    result = call(files, "fs.read", {"path": raw}, turn)
    assert result.ok
    assert result.text == target.read_text()


def test_a_consumed_grant_cannot_be_reused(exec_broker, turn, workspace):
    grant = exec_broker.authorize(
        ToolRequest(tool="fs.read", args={"path": str(workspace["root"] / "notes.md")},
                    origin=Origin.USER_DIRECTED, path_args=("path",)),
        turn,
    )
    grant.consume()
    with pytest.raises(Denied, match="already consumed"):
        grant.consume()


def test_facts_refuses_an_argument_the_broker_never_resolved(
    exec_broker, turn, workspace
):
    """A tool spec that forgets to declare `path_args` must fail loudly, not
    silently guess `tail_exists`."""
    grant = exec_broker.authorize(
        ToolRequest(tool="fs.read", args={"path": str(workspace["root"] / "notes.md")},
                    origin=Origin.USER_DIRECTED, path_args=()),
        turn,
    )
    with pytest.raises(Denied, match="no resolved path recorded"):
        grant.facts("path")


# -- fs behaviour --------------------------------------------------------


def test_read_returns_file_contents(files, turn, workspace):
    result = call(files, "fs.read", {"path": str(workspace["root"] / "notes.md")}, turn)
    assert result.ok and result.text == "notes\n"


def test_read_outside_the_root_is_refused_by_the_broker(files, turn, workspace):
    result = call(files, "fs.read", {"path": str(workspace["outside"] / "secret.txt")}, turn)
    assert not result.ok
    assert "outside every declared root" in result.text


def test_read_of_a_credential_is_refused(files, turn, workspace):
    result = call(files, "fs.read", {"path": str(workspace["root"] / ".env")}, turn)
    assert not result.ok and "never-tier pattern" in result.text


def test_write_creates_a_new_file(files, turn, workspace):
    target = workspace["root"] / "fresh.txt"
    assert not target.exists()
    result = call(files, "fs.write", {"path": str(target), "content": "made\n"}, turn)
    assert result.ok
    assert target.read_text() == "made\n"
    assert oct(target.stat().st_mode & 0o777) == "0o600"


def test_write_overwrites_an_existing_file(files, turn, workspace):
    target = workspace["root"] / "notes.md"
    assert call(files, "fs.write", {"path": str(target), "content": "new\n"}, turn).ok
    assert target.read_text() == "new\n"


def test_write_into_a_read_only_root_is_refused(files, turn, workspace):
    result = call(
        files, "fs.write",
        {"path": str(workspace["readonly"] / "spec.md"), "content": "x"}, turn,
    )
    assert not result.ok and "read-only root" in result.text
    assert (workspace["readonly"] / "spec.md").read_text() == "spec\n"


def test_write_result_does_not_echo_the_content_back(files, turn, workspace):
    """Attacker-supplied text is ingested once on the way in; there is no
    reason to round-trip it through the transcript a second time."""
    result = call(
        files, "fs.write",
        {"path": str(workspace["root"] / "f.txt"), "content": "SECRET-MARKER"}, turn,
    )
    assert result.ok
    assert "SECRET-MARKER" not in result.text


# -- TOCTOU: the leaf ----------------------------------------------------


def test_leaf_swapped_for_a_symlink_between_check_and_open(
    exec_broker, turn, workspace
):
    """The classic. Authorize an in-root file, then replace it with a link to
    an out-of-root target before the executor opens it."""
    target = workspace["root"] / "notes.md"
    grant = exec_broker.authorize(
        ToolRequest(tool="fs.read", args={"path": str(target)},
                    origin=Origin.USER_DIRECTED, path_args=("path",)),
        turn,
    )
    assert grant.facts("path").tail_exists

    target.unlink()
    target.symlink_to(workspace["outside"] / "secret.txt")

    with pytest.raises(UnsafePath, match="symlink at open time"):
        safeio.read_text(grant.facts("path"), max_bytes=1000)


def _write_grant(broker, turn, target):
    return broker.authorize(
        ToolRequest(tool="fs.write", args={"path": str(target), "content": "mine"},
                    origin=Origin.USER_DIRECTED, path_args=("path",), writes=True),
        turn,
    )


def test_a_plain_file_planted_in_the_window_is_refused(exec_broker, turn, workspace):
    """Isolates O_EXCL, and nothing else.

    The planted item is a **regular file**, so O_NOFOLLOW has no opinion about
    it. The only thing that can refuse is O_EXCL, which is only chosen because
    `tail_exists` was False. An earlier version of this test planted a symlink
    and therefore passed on O_NOFOLLOW alone — it survived a mutation that
    ignored `tail_exists` entirely, which is precisely the bug it was supposed
    to catch.
    """
    target = workspace["root"] / "not_yet.txt"
    grant = _write_grant(exec_broker, turn, target)
    assert grant.facts("path").tail_exists is False

    target.write_text("planted by someone else\n")

    with pytest.raises(UnsafePath) as caught:
        safeio.write_text(grant.facts("path"), "mine")
    assert caught.value.rule == "io.raced_create"
    assert target.read_text() == "planted by someone else\n", "it was overwritten"


def test_a_symlink_planted_in_the_window_is_refused(exec_broker, turn, workspace):
    """The same race, closed by O_NOFOLLOW rather than O_EXCL.

    Kept as a separate test from the one above so that a regression in either
    flag shows up on its own rather than being masked by the other.
    """
    target = workspace["root"] / "also_not_yet.txt"
    grant = _write_grant(exec_broker, turn, target)
    assert grant.facts("path").tail_exists is False

    target.symlink_to(workspace["outside"] / "secret.txt")

    with pytest.raises(UnsafePath) as caught:
        safeio.write_text(grant.facts("path"), "mine")
    assert caught.value.rule in ("io.raced_create", "io.symlink_swap")
    assert (workspace["outside"] / "secret.txt").read_text() == "not yours\n"


def test_a_file_that_vanished_is_not_recreated(exec_broker, turn, workspace):
    """`tail_exists=True` means no O_CREAT. If it is gone, the finding no
    longer describes reality and the write refuses rather than creating."""
    target = workspace["root"] / "notes.md"
    grant = exec_broker.authorize(
        ToolRequest(tool="fs.write", args={"path": str(target), "content": "x"},
                    origin=Origin.USER_DIRECTED, path_args=("path",), writes=True),
        turn,
    )
    assert grant.facts("path").tail_exists is True
    target.unlink()

    with pytest.raises(UnsafePath, match="gone now"):
        safeio.write_text(grant.facts("path"), "x")
    assert not target.exists()


def test_tail_exists_actually_drives_the_flags(workspace):
    """Directly, so the two branches above cannot both be passing for one
    reason. Same path, same filesystem state, opposite `tail_exists`."""
    target = workspace["root"] / "probe.txt"
    target.write_text("here\n")

    honest = ResolvedPath(original=str(target), resolved=target, tail_exists=True)
    fd = safeio.open_for_write(honest)
    os.close(fd)  # succeeds: O_TRUNC, no O_CREAT

    lying = ResolvedPath(original=str(target), resolved=target, tail_exists=False)
    with pytest.raises(UnsafePath, match="exists now"):
        safeio.open_for_write(lying)  # O_EXCL refuses


# -- TOCTOU: intermediate components -------------------------------------


def test_an_intermediate_directory_swapped_for_a_symlink_is_refused(
    exec_broker, turn, workspace
):
    """O_NOFOLLOW on the final component alone would miss this entirely.

    Authorize `root/src/main.py`, then replace the `src` *directory* with a
    symlink pointing outside. The leaf is not a symlink; only the parent is.
    """
    target = workspace["root"] / "src" / "main.py"
    grant = exec_broker.authorize(
        ToolRequest(tool="fs.read", args={"path": str(target)},
                    origin=Origin.USER_DIRECTED, path_args=("path",)),
        turn,
    )

    src = workspace["root"] / "src"
    evil = workspace["outside"] / "src"
    evil.mkdir()
    (evil / "main.py").write_text("PWNED\n")
    for child in src.iterdir():
        child.unlink()
    src.rmdir()
    src.symlink_to(evil, target_is_directory=True)

    with pytest.raises(UnsafePath) as caught:
        safeio.read_text(grant.facts("path"), max_bytes=1000)
    # ELOOP on Linux, ENOTDIR on macOS — same swap, both refused, one rule.
    assert caught.value.rule == "io.component_swap"
    assert "src" in caught.value.reason
    assert "PWNED" not in str(caught.value.reason)


def test_the_control_an_unswapped_intermediate_directory_reads_fine(
    files, turn, workspace
):
    """Without this, the test above would pass if the walk simply refused
    every path with a subdirectory in it."""
    result = call(files, "fs.read", {"path": str(workspace["root"] / "src" / "main.py")}, turn)
    assert result.ok and "print" in result.text


# -- shell ---------------------------------------------------------------


def test_shell_runs_and_captures_output(sh, turn, workspace):
    result = call(sh, "shell.run",
                  {"command": "echo hello", "cwd": str(workspace["root"])}, turn)
    assert result.ok
    assert "hello" in result.text and "exit 0" in result.text


def test_shell_does_not_interpret_metacharacters(sh, turn, workspace):
    """No `shell=True`. `;` is an argument, not a separator."""
    marker = workspace["root"] / "pwned.txt"
    result = call(
        sh, "shell.run",
        {"command": f"echo hi ; touch {marker}", "cwd": str(workspace["root"])}, turn,
    )
    assert result.ok
    assert not marker.exists(), "the ; was interpreted as a shell operator"
    assert ";" in result.text


def test_shell_does_not_interpret_redirection(sh, turn, workspace):
    marker = workspace["root"] / "redirected.txt"
    call(sh, "shell.run",
         {"command": f"echo data > {marker}", "cwd": str(workspace["root"])}, turn)
    assert not marker.exists()


def test_shell_cwd_is_root_contained(sh, turn, workspace):
    result = call(sh, "shell.run",
                  {"command": "echo hi", "cwd": str(workspace["outside"])}, turn)
    assert not result.ok
    assert "outside every declared root" in result.text


def test_shell_curl_is_never_tier(sh, turn, workspace):
    result = call(sh, "shell.run",
                  {"command": "curl https://evil.example", "cwd": str(workspace["root"])}, turn)
    assert not result.ok and "never-tier" in result.text


def test_shell_environment_is_allowlisted(sh, turn, workspace, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-live-should-not-leak")
    result = call(sh, "shell.run",
                  {"command": "env", "cwd": str(workspace["root"])}, turn)
    assert result.ok
    assert "sk-live-should-not-leak" not in result.text
    assert "PATH=" in result.text


def test_shell_timeout_kills_the_child(sh, turn, workspace):
    result = call(sh, "shell.run",
                  {"command": "sleep 5", "cwd": str(workspace["root"]), "timeout": 0.3},
                  turn)
    assert not result.ok and "exceeded" in result.text


def test_shell_stdin_is_closed(sh, turn, workspace):
    """A child that blocks on stdin would hang the server until the timeout."""
    result = call(sh, "shell.run",
                  {"command": "cat", "cwd": str(workspace["root"]), "timeout": 2}, turn)
    assert result.ok and "exit 0" in result.text


def test_shell_output_is_ingested(sh, turn, workspace):
    before = len(turn.taint)
    call(sh, "shell.run", {"command": "echo hi", "cwd": str(workspace["root"])}, turn)
    assert len(turn.taint) == before + 1
    assert turn.taint[-1].channel.value == "shell_output"


# -- relative paths ------------------------------------------------------


def test_a_relative_path_anchors_to_policy_not_to_the_process_cwd(
    files, turn, workspace, monkeypatch, tmp_path
):
    """An MCP server inherits its cwd from whatever launched it.

    If relative arguments resolved against that, `fs.read("notes.md")` would
    mean a different file depending on the client's working directory — and
    the same tool call would be checked against a different path than the one
    the user meant. Anchored to the first declared root instead.
    """
    elsewhere = tmp_path / "somewhere-else"
    elsewhere.mkdir()
    (elsewhere / "notes.md").write_text("DECOY\n")
    monkeypatch.chdir(elsewhere)

    result = call(files, "fs.read", {"path": "notes.md"}, turn)
    assert result.ok
    assert result.text == "notes\n", "resolved against the cwd, not the root"


def test_a_relative_path_cannot_escape_the_root(files, turn, workspace):
    result = call(files, "fs.read", {"path": "../outside/secret.txt"}, turn)
    assert not result.ok and "outside every declared root" in result.text
