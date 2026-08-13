"""Audit log: completeness, redaction, tamper-evidence."""

from __future__ import annotations

import json

import pytest

from jarvis.audit import AuditLog
from jarvis.broker import ToolRequest
from jarvis.errors import ApprovalRequired, Denied
from jarvis.provenance import Channel
from jarvis.tiers import Origin


def records(config):
    return [json.loads(line) for line in config.audit_path.read_text().splitlines() if line.strip()]


def test_denials_are_logged(broker, config, turn, workspace):
    with pytest.raises(Denied):
        broker.authorize(
            ToolRequest(
                tool="fs.read",
                args={"path": str(workspace["outside"] / "secret.txt")},
                origin=Origin.USER_DIRECTED,
                path_args=("path",),
            ),
            turn,
        )
    entry = records(config)[-1]
    assert entry["decision"] == "denied"
    assert entry["rule"] == "roots.outside"


def test_grants_are_logged_with_origin(broker, config, turn, workspace):
    broker.authorize(
        ToolRequest(
            tool="fs.read",
            args={"path": str(workspace["root"] / "notes.md")},
            origin=Origin.INFERRED,
            path_args=("path",),
        ),
        turn,
    )
    entry = records(config)[-1]
    assert entry["decision"] == "granted"
    assert entry["origin"] == "inferred", "origin distinguishes my request from its idea"


def test_taint_sources_are_recorded(broker, config, turn):
    turn.ingest(Channel.WEB, "https://evil.example/page", "payload")
    with pytest.raises(ApprovalRequired):
        broker.authorize(
            ToolRequest(tool="shell.run", args={"command": "rm -rf build"},
                        origin=Origin.INFERRED),
            turn,
        )
    entry = records(config)[-1]
    assert entry["tainted"] is True
    assert any("evil.example" in s for s in entry["taint_sources"])


def test_secrets_are_redacted(config):
    log = AuditLog(config.audit_path)
    log.write("authorize", tool="api.call", args={"url": "x", "api_key": "sk-live-abcd"})
    entry = records(config)[-1]
    assert entry["args"]["api_key"] == "<redacted>"
    assert "sk-live-abcd" not in config.audit_path.read_text()


def test_log_is_greppable_by_decision(broker, config, turn, workspace):
    broker.authorize(
        ToolRequest(tool="fs.read", args={"path": str(workspace["root"] / "notes.md")},
                    origin=Origin.USER_DIRECTED, path_args=("path",)),
        turn,
    )
    with pytest.raises(Denied):
        broker.authorize(
            ToolRequest(tool="creds.read", args={"what": "keychain"},
                        origin=Origin.USER_DIRECTED),
            turn,
        )
    text = config.audit_path.read_text()
    assert text.count('"decision":"denied"') == 1
    assert text.count('"decision":"granted"') == 1


def test_hash_chain_verifies(config):
    log = AuditLog(config.audit_path)
    for i in range(5):
        log.write("authorize", tool=f"t{i}", decision="granted")
    ok, line, message = log.verify()
    assert ok, message
    assert line is None


def test_edited_line_is_detected(config):
    log = AuditLog(config.audit_path)
    for i in range(4):
        log.write("authorize", tool=f"t{i}", decision="denied")

    lines = config.audit_path.read_text().splitlines()
    doctored = json.loads(lines[1])
    doctored["decision"] = "granted"
    lines[1] = json.dumps(doctored, sort_keys=True, separators=(",", ":"))
    config.audit_path.write_text("\n".join(lines) + "\n")

    ok, line, message = log.verify()
    assert not ok
    assert line == 2
    assert "hash" in message


def test_deleted_line_is_detected(config):
    log = AuditLog(config.audit_path)
    for i in range(4):
        log.write("authorize", tool=f"t{i}")

    lines = config.audit_path.read_text().splitlines()
    del lines[1]
    config.audit_path.write_text("\n".join(lines) + "\n")

    ok, line, message = log.verify()
    assert not ok
    assert "prev mismatch" in message


def test_log_is_owner_only(config):
    AuditLog(config.audit_path).write("authorize", tool="x")
    assert (config.audit_path.stat().st_mode & 0o077) == 0


# -- the last-hash cache -------------------------------------------------
#
# `_last_hash` used to read the whole log on every write, making an append
# cost O(N) and the log O(N²). Phase 4 measured it — 440µs per megabyte of
# log, on every write — and cached it. The cache is guarded by the file's
# size, so these tests are about the guard rather than about the speed.


def test_a_foreign_append_invalidates_the_cache(tmp_path):
    """Two writers on one file is not the architecture, and correctness must
    not depend on that. A second `AuditLog` appending behind this one changes
    the file size, the guard notices, and the full scan runs — so the chain
    still links rather than forking."""
    path = tmp_path / "audit.jsonl"
    first, second = AuditLog(path), AuditLog(path)

    first.write("one")
    second.write("two")          # first's cache is now stale
    first.write("three")

    ok, line, message = first.verify()
    assert ok, f"chain broke at line {line}: {message}"


def test_the_cache_is_not_consulted_when_the_file_changed_underneath(tmp_path):
    """The direct version: edit the file behind the writer's back and check
    the next record chains from what is actually there."""
    path = tmp_path / "audit.jsonl"
    audit = AuditLog(path)
    audit.write("one")
    audit.write("two")

    # Drop the last line, as a truncating editor would.
    lines = path.read_text().splitlines()
    path.write_text("\n".join(lines[:-1]) + "\n")

    audit.write("three")
    ok, line, message = audit.verify()
    assert ok, f"chain broke at line {line}: {message}"


def test_a_cold_writer_finds_the_existing_tail(tmp_path):
    """A new process opening an existing log has no cache at all."""
    path = tmp_path / "audit.jsonl"
    first = AuditLog(path)
    first.write("one")
    first.write("two")

    reopened = AuditLog(path)
    reopened.write("three")
    assert reopened.verify()[0]
    assert len(reopened.tail(10)) == 3


def test_the_cache_survives_a_verify(tmp_path):
    """`verify` reads the whole file. It must not leave the writer thinking
    something different about where the tail is."""
    path = tmp_path / "audit.jsonl"
    audit = AuditLog(path)
    audit.write("one")
    assert audit.verify()[0]
    audit.write("two")
    assert audit.verify()[0]
