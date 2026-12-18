"""The expanded filesystem surface: search, mkdir, move, copy, patch, delete.

Every one of these reaches the disk through `safeio`, so the containment and
symlink guarantees are the ones the Phase 2 suites already prove. What is
tested here is the *new* behaviour: that each tool does what it says, refuses
what it should, and goes through the broker like everything else.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from jarvis.broker import Broker
from jarvis.config import PolicyConfig, ToolRule
from jarvis.device import host
from jarvis.provenance import TurnContext
from jarvis.servers import fsx
from jarvis.tiers import Origin, Tier


@pytest.fixture
def fsenv(tmp_path):
    root = (tmp_path / "work").resolve()
    (root / "notes").mkdir(parents=True)
    (root / "notes" / "one.md").write_text("alpha\nbeta\ngamma\n")
    (root / "notes" / "two.md").write_text("delta\nbeta\n")
    (root / "readme.txt").write_text("top level\n")
    config = PolicyConfig(
        roots=[root],
        tool_rules=[ToolRule(tool="*", tier=Tier.AUTO)],
        audit_path=tmp_path / "audit.jsonl",
        killswitch_path=tmp_path / "HALTED",
        queue_path=tmp_path / "queue.jsonl",
        memory_path=root / "memory.jsonl",
    )
    broker = Broker(config)
    return {"root": root, "tmp": tmp_path, "broker": broker,
            "server": fsx.build(broker)}


def run(fsenv, tool, **args):
    turn = TurnContext(user_present=True, device=host())
    return fsenv["server"].dispatch(tool, args, turn,
                                    origin=Origin.USER_DIRECTED).text


# -- search ----------------------------------------------------------------


def test_search_finds_by_name(fsenv):
    out = run(fsenv, "fs.search", root=str(fsenv["root"]), pattern="*.md")
    assert "one.md" in out and "two.md" in out
    assert "readme.txt" not in out


def test_search_finds_by_content_and_cites_the_line(fsenv):
    out = run(fsenv, "fs.search", root=str(fsenv["root"]), pattern="*.md",
              contains="gamma")
    assert "one.md:3" in out
    assert "two.md" not in out


def test_search_reports_no_matches_rather_than_nothing(fsenv):
    assert run(fsenv, "fs.search", root=str(fsenv["root"]),
               contains="nonexistent-string") == "no matches"


def test_search_skips_hidden_directories(fsenv):
    (fsenv["root"] / ".git").mkdir()
    (fsenv["root"] / ".git" / "buried.md").write_text("beta")
    out = run(fsenv, "fs.search", root=str(fsenv["root"]), pattern="*.md")
    assert "buried.md" not in out


def test_search_cannot_escape_the_roots(fsenv):
    out = run(fsenv, "fs.search", root=str(fsenv["tmp"]), pattern="*")
    assert "outside every declared root" in out


# -- mkdir, move, copy -----------------------------------------------------


def test_mkdir_creates_one_level(fsenv):
    run(fsenv, "fs.mkdir", path=str(fsenv["root"] / "fresh"))
    assert (fsenv["root"] / "fresh").is_dir()


def test_mkdir_refuses_an_existing_directory(fsenv):
    out = run(fsenv, "fs.mkdir", path=str(fsenv["root"] / "notes"))
    assert "already exists" in out


def test_mkdir_with_parents_builds_the_chain(fsenv):
    run(fsenv, "fs.mkdir", path=str(fsenv["root"] / "a" / "b" / "c"),
        parents=True)
    assert (fsenv["root"] / "a" / "b" / "c").is_dir()


def test_move_renames(fsenv):
    source = fsenv["root"] / "readme.txt"
    target = fsenv["root"] / "notes" / "moved.txt"
    run(fsenv, "fs.move", source=str(source), destination=str(target))
    assert target.read_text() == "top level\n"
    assert not source.exists()


def test_move_refuses_a_destination_outside_the_roots(fsenv):
    out = run(fsenv, "fs.move", source=str(fsenv["root"] / "readme.txt"),
              destination=str(fsenv["tmp"] / "escaped.txt"))
    assert "outside every declared root" in out
    assert (fsenv["root"] / "readme.txt").exists()


def test_copy_duplicates_a_file(fsenv):
    run(fsenv, "fs.copy", source=str(fsenv["root"] / "readme.txt"),
        destination=str(fsenv["root"] / "copy.txt"))
    assert (fsenv["root"] / "copy.txt").read_text() == "top level\n"
    assert (fsenv["root"] / "readme.txt").exists()


def test_copy_refuses_to_overwrite(fsenv):
    out = run(fsenv, "fs.copy", source=str(fsenv["root"] / "readme.txt"),
              destination=str(fsenv["root"] / "notes" / "one.md"))
    assert "already exists" in out
    assert "alpha" in (fsenv["root"] / "notes" / "one.md").read_text()


def test_copy_refuses_a_directory(fsenv):
    out = run(fsenv, "fs.copy", source=str(fsenv["root"] / "notes"),
              destination=str(fsenv["root"] / "notes-copy"))
    assert "one file at a time" in out or "directory" in out.lower()


# -- patch -----------------------------------------------------------------


def test_patch_replaces_one_span(fsenv):
    target = fsenv["root"] / "notes" / "one.md"
    run(fsenv, "fs.patch", path=str(target), old_text="beta", new_text="BETA")
    assert target.read_text() == "alpha\nBETA\ngamma\n"


def test_patch_refuses_text_that_is_not_there(fsenv):
    target = fsenv["root"] / "notes" / "one.md"
    before = target.read_text()
    out = run(fsenv, "fs.patch", path=str(target), old_text="omega",
              new_text="x")
    assert "not in" in out
    assert target.read_text() == before


def test_patch_refuses_an_ambiguous_match(fsenv):
    """The point of refusing: replacing the first of three is a silent edit
    to a line the user never looked at."""
    target = fsenv["root"] / "notes" / "repeat.md"
    target.write_text("x\nx\nx\n")
    out = run(fsenv, "fs.patch", path=str(target), old_text="x", new_text="y")
    assert "appears 3 times" in out
    assert target.read_text() == "x\nx\nx\n"


def test_patch_refuses_empty_old_text(fsenv):
    out = run(fsenv, "fs.patch", path=str(fsenv["root"] / "readme.txt"),
              old_text="", new_text="whatever")
    assert "fs.write" in out


# -- deletion --------------------------------------------------------------


def test_delete_goes_to_the_trash_not_oblivion(fsenv):
    """Recoverability is the whole reason this is the default: a model that
    deletes the wrong file should cost a trip to the Trash."""
    target = fsenv["root"] / "readme.txt"
    out = run(fsenv, "fs.delete", path=str(target))
    assert "Trash" in out
    assert not target.exists()


def test_purge_is_a_separate_tool_so_policy_can_refuse_it():
    """A flag is something a model can set; a separate tool is something
    policy can deny. policy.toml ships fs.purge at never-tier."""
    from jarvis.config import load

    config = load(Path(__file__).resolve().parents[1] / "policy.toml")
    assert config.tier_for_tool("fs.purge", {})[0] is Tier.NEVER
    assert config.tier_for_tool("fs.delete", {})[0] is Tier.CONFIRM


def test_purge_permanently_removes_when_policy_allows(fsenv):
    target = fsenv["root"] / "readme.txt"
    out = run(fsenv, "fs.purge", path=str(target))
    assert "permanently deleted" in out
    assert not target.exists()


# -- the boundary still holds ----------------------------------------------


def test_every_new_tool_refuses_a_path_outside_the_roots(fsenv):
    outside = fsenv["tmp"] / "outside.txt"
    outside.write_text("not yours")
    for tool, args in [
        ("fs.mkdir", {"path": str(fsenv["tmp"] / "new")}),
        ("fs.patch", {"path": str(outside), "old_text": "not", "new_text": "x"}),
        ("fs.delete", {"path": str(outside)}),
        ("fs.purge", {"path": str(outside)}),
    ]:
        out = run(fsenv, tool, **args)
        assert "outside every declared root" in out, f"{tool} escaped"
    assert outside.read_text() == "not yours"


def test_every_new_tool_refuses_a_credential_file(fsenv):
    secret = fsenv["root"] / ".env"
    secret.write_text("API_KEY=live")
    for tool, args in [
        ("fs.patch", {"path": str(secret), "old_text": "live", "new_text": "x"}),
        ("fs.delete", {"path": str(secret)}),
        ("fs.copy", {"source": str(secret),
                     "destination": str(fsenv["root"] / "leak.txt")}),
    ]:
        out = run(fsenv, tool, **args)
        assert "never-tier pattern" in out, f"{tool} touched a credential file"
    assert not (fsenv["root"] / "leak.txt").exists()
