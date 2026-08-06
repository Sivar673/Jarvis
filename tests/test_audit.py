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
