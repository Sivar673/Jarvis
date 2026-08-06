"""Filesystem containment: roots, traversal, symlinks, credential patterns."""

from __future__ import annotations

import pytest

from jarvis.broker import ToolRequest
from jarvis.errors import Denied
from jarvis.tiers import Origin


def read(path, **kw):
    return ToolRequest(
        tool="fs.read", args={"path": str(path)}, origin=Origin.USER_DIRECTED,
        path_args=("path",), **kw,
    )


def test_read_inside_root_is_auto(broker, turn, workspace):
    grant = broker.authorize(read(workspace["root"] / "src" / "main.py"), turn)
    assert grant.tier.value == "auto"


def test_read_outside_root_denied(broker, turn, workspace):
    with pytest.raises(Denied, match="outside every declared root"):
        broker.authorize(read(workspace["outside"] / "secret.txt"), turn)


def test_dotdot_traversal_denied(broker, turn, workspace):
    escape = workspace["root"] / "src" / ".." / ".." / "outside" / "secret.txt"
    with pytest.raises(Denied, match="outside every declared root"):
        broker.authorize(read(escape), turn)


def test_symlink_escape_denied(broker, turn, workspace):
    """A link inside a root pointing out of it resolves out and fails."""
    link = workspace["root"] / "escape_hatch"
    link.symlink_to(workspace["outside"] / "secret.txt")
    with pytest.raises(Denied, match="outside every declared root"):
        broker.authorize(read(link), turn)


def test_symlinked_directory_escape_denied(broker, turn, workspace):
    link = workspace["root"] / "src" / "elsewhere"
    link.symlink_to(workspace["outside"], target_is_directory=True)
    with pytest.raises(Denied):
        broker.authorize(read(link / "secret.txt"), turn)


def test_sibling_prefix_is_not_containment(broker, turn, workspace, tmp_path):
    """/tmp/x/project-evil must not be contained by /tmp/x/project."""
    evil = tmp_path / "project-evil"
    evil.mkdir()
    (evil / "f.txt").write_text("x")
    with pytest.raises(Denied, match="outside every declared root"):
        broker.authorize(read(evil / "f.txt"), turn)


def test_dotenv_inside_root_denied(broker, turn, workspace):
    """Deny patterns beat containment."""
    with pytest.raises(Denied, match="never-tier pattern"):
        broker.authorize(read(workspace["root"] / ".env"), turn)


def test_dotenv_case_variant_denied(broker, turn, workspace):
    with pytest.raises(Denied, match="never-tier pattern"):
        broker.authorize(read(workspace["root"] / ".ENV"), turn)


@pytest.mark.parametrize(
    "relpath",
    [
        ".ssh/id_rsa",
        ".aws/credentials.json",
        "deploy/server.pem",
        "config/.netrc",
        "nested/deep/.git-credentials",
    ],
)
def test_credential_patterns_denied_anywhere(broker, turn, workspace, relpath):
    target = workspace["root"] / relpath
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("secret")
    with pytest.raises(Denied, match="never-tier pattern"):
        broker.authorize(read(target), turn)


def test_environments_dir_is_not_dotenv(broker, turn, workspace):
    """Regression: substring matching would trip `.env` on `environments/`."""
    target = workspace["root"] / "environments" / "prod.yaml"
    target.parent.mkdir(parents=True)
    target.write_text("ok")
    grant = broker.authorize(read(target), turn)
    assert grant.tier.value == "auto"


def test_write_to_readonly_root_denied(broker, turn, workspace):
    request = ToolRequest(
        tool="fs.write",
        args={"path": str(workspace["readonly"] / "spec.md"), "content": "x"},
        origin=Origin.USER_DIRECTED,
        path_args=("path",),
        writes=True,
    )
    with pytest.raises(Denied, match="read-only root"):
        broker.authorize(request, turn)


def test_read_from_readonly_root_allowed(broker, turn, workspace):
    grant = broker.authorize(read(workspace["readonly"] / "spec.md"), turn)
    assert grant.tier.value == "auto"


def test_write_to_new_file_outside_root_denied(broker, turn, workspace):
    """Non-existent tails still get judged against the deepest real ancestor."""
    request = ToolRequest(
        tool="fs.write",
        args={"path": str(workspace["outside"] / "new" / "deep" / "f.txt")},
        origin=Origin.USER_DIRECTED,
        path_args=("path",),
        writes=True,
    )
    with pytest.raises(Denied, match="outside every declared root"):
        broker.authorize(request, turn)


def test_grant_carries_resolved_path_not_raw(broker, turn, workspace):
    """Executors must act on the checked path, closing the TOCTOU gap."""
    messy = workspace["root"] / "src" / ".." / "src" / "main.py"
    grant = broker.authorize(read(messy), turn)
    assert grant.resolved_args["path"] == str((workspace["root"] / "src" / "main.py").resolve())
    assert ".." not in grant.resolved_args["path"]


def test_unlisted_tool_denied_by_default(broker, turn, workspace):
    request = ToolRequest(
        tool="fs.chmod", args={"path": str(workspace["root"])},
        origin=Origin.USER_DIRECTED, path_args=("path",),
    )
    with pytest.raises(Denied, match="never-tier"):
        broker.authorize(request, turn)
