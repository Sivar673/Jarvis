"""Handles: what replaced the type system when the broker crossed a wire.

In-process, a `Grant` could not exist without a policy decision having made
it. Serialization destroys that: JSON is JSON. These tests cover the three
properties that replace it — unguessable, connection-bound, single-use — plus
the one that follows from Phase 2's architecture and is easy to miss: a handle
must never reach a log or an error string, because those go to the model.
"""

from __future__ import annotations

import json
import shutil
import tempfile
from pathlib import Path

import pytest

from jarvis.audit import AuditLog
from jarvis.config import PolicyConfig, ToolRule
from jarvis.errors import Denied
from jarvis.killswitch import KillSwitch
from jarvis.service.client import BrokerClient
from jarvis.service.protocol import ProtocolError, new_handle, redact
from jarvis.service.server import BrokerService
from jarvis.tiers import Origin, Tier


@pytest.fixture
def short_socket():
    directory = Path(tempfile.mkdtemp(prefix="jv"))
    try:
        yield directory / "b.sock"
    finally:
        shutil.rmtree(directory, ignore_errors=True)


@pytest.fixture
def config(workspace, tmp_path):
    return PolicyConfig(
        roots=[workspace["root"].resolve()],
        tool_rules=[
            ToolRule(tool="fs.read", tier=Tier.AUTO),
            ToolRule(tool="fs.write", tier=Tier.CONFIRM),
        ],
        default_tier=Tier.NEVER,
        audit_path=tmp_path / "audit.jsonl",
        killswitch_path=tmp_path / "HALTED",
        queue_path=tmp_path / "queue.jsonl",
        policy_path=tmp_path / "policy.toml",
    )


@pytest.fixture
def service(config, short_socket):
    service = BrokerService(config, socket_path=short_socket)
    with service.running():
        yield service


@pytest.fixture
def client(service):
    with BrokerClient(service.socket_path) as client:
        yield client


def read_verdict(client, config, turn_id):
    return client.authorize(
        tool="fs.read", args={"path": str(config.roots[0] / "notes.md")},
        turn_id=turn_id, origin=Origin.USER_DIRECTED, path_args=("path",),
    )


# -- the three properties ------------------------------------------------


def test_a_handle_is_opaque_and_unguessable():
    handles = {new_handle() for _ in range(1000)}
    assert len(handles) == 1000
    assert all(len(h) == 32 and all(c in "0123456789abcdef" for c in h)
               for h in handles)


def test_a_handle_redeems_once(client, config):
    turn = client.begin_turn(user_present=True)
    verdict = read_verdict(client, config, turn)
    assert verdict.granted

    grant = client.redeem(verdict.handle)
    assert grant.tool == "fs.read"
    with pytest.raises(ProtocolError):
        client.redeem(verdict.handle)


def test_a_handle_cannot_be_redeemed_by_another_connection(service, config):
    """The property that matters, because theft beats guessing.

    Everything on this machine runs as one uid, so "another process got hold
    of the handle" is not far-fetched. Binding makes a stolen handle inert.
    """
    with BrokerClient(service.socket_path) as owner, \
         BrokerClient(service.socket_path) as thief:
        turn = owner.begin_turn(user_present=True)
        verdict = read_verdict(owner, config, turn)

        with pytest.raises(ProtocolError):
            thief.redeem(verdict.handle)

        # The theft attempt must not have destroyed the legitimate holder's
        # authorization — otherwise a failed theft is a denial of service.
        assert owner.redeem(verdict.handle).tool == "fs.read"


def test_an_unknown_handle_is_refused(client):
    with pytest.raises(ProtocolError):
        client.redeem(new_handle())


def test_handles_die_with_their_connection(service, config):
    """A handle outliving its connection is an authorization nobody will use
    and anybody could."""
    client = BrokerClient(service.socket_path)
    turn = client.begin_turn(user_present=True)
    verdict = read_verdict(client, config, turn)
    client.close()

    with BrokerClient(service.socket_path) as other:
        with pytest.raises(ProtocolError):
            other.redeem(verdict.handle)


def test_stopping_the_service_revokes_live_handles(config, short_socket):
    service = BrokerService(config, socket_path=short_socket)
    with service.running():
        with BrokerClient(service.socket_path) as client:
            turn = client.begin_turn(user_present=True)
            read_verdict(client, config, turn)
            assert len(service.handles) == 1
    assert len(service.handles) == 0


# -- handles must never reach the model ----------------------------------


def test_a_handle_never_appears_in_the_audit_log(client, config):
    """Phase 2's ingest chokepoint feeds tool results *and error messages* to
    the model. A handle in a log line is a capability handed to the component
    this system exists to contain."""
    turn = client.begin_turn(user_present=True)
    verdict = read_verdict(client, config, turn)
    client.redeem(verdict.handle)
    with pytest.raises(ProtocolError):
        client.redeem(verdict.handle)

    log = config.audit_path.read_text()
    assert verdict.handle not in log


def test_a_refusal_message_never_quotes_the_handle(client, config):
    turn = client.begin_turn(user_present=True)
    verdict = read_verdict(client, config, turn)
    client.redeem(verdict.handle)

    with pytest.raises(ProtocolError) as caught:
        client.redeem(verdict.handle)
    assert verdict.handle not in str(caught.value)


def test_a_refusal_does_not_say_which_reason_applied(service, config):
    """"Wrong connection" versus "already used" is an oracle for whoever is
    probing. The service's own audit line carries the real reason."""
    with BrokerClient(service.socket_path) as owner, \
         BrokerClient(service.socket_path) as thief:
        turn = owner.begin_turn(user_present=True)
        verdict = read_verdict(owner, config, turn)

        with pytest.raises(ProtocolError) as stolen:
            thief.redeem(verdict.handle)
        owner.redeem(verdict.handle)
        with pytest.raises(ProtocolError) as replayed:
            owner.redeem(verdict.handle)

    assert str(stolen.value) == str(replayed.value)

    reasons = [json.loads(l)["reason"]
               for l in config.audit_path.read_text().splitlines()
               if '"redemption_refused"' in l]
    assert any("connection" in r for r in reasons)
    assert any("already redeemed" in r for r in reasons)


def test_redact_strips_handle_shaped_strings():
    handle = new_handle()
    assert handle not in redact(f"failed for {handle} on connection 3")
    assert "<handle:redacted>" in redact(handle)


# -- redemption re-checks what authorization checked ---------------------


def test_the_kill_switch_is_re_checked_at_redemption(client, config):
    """A handle issued before a halt must not still open a file after it.

    The window between authorize and redeem is exactly when someone reaching
    for the kill switch is most likely to hit it.
    """
    turn = client.begin_turn(user_present=True)
    verdict = read_verdict(client, config, turn)
    assert verdict.granted

    KillSwitch(config.killswitch_path).engage("mid-flight")

    with pytest.raises(ProtocolError, match="halted"):
        client.redeem(verdict.handle)


def test_the_control_redemption_works_without_a_halt(client, config):
    turn = client.begin_turn(user_present=True)
    verdict = read_verdict(client, config, turn)
    assert client.redeem(verdict.handle).tool == "fs.read"


def test_a_redeemed_grant_carries_the_resolver_findings(client, config, workspace):
    """`tail_exists` has to survive the wire or safeio picks the wrong flags."""
    turn = client.begin_turn(user_present=True)
    verdict = read_verdict(client, config, turn)
    grant = client.redeem(verdict.handle)

    facts = grant.facts("path")
    assert facts.tail_exists is True
    assert facts.resolved == (workspace["root"] / "notes.md").resolve()


def test_a_grant_for_a_missing_file_reports_tail_exists_false(client, config):
    turn = client.begin_turn(user_present=True)
    verdict = client.authorize(
        tool="fs.write",
        args={"path": str(config.roots[0] / "brand_new.txt"), "content": "x"},
        turn_id=turn, origin=Origin.USER_DIRECTED, path_args=("path",),
        writes=True,
    )
    # Confirm tier, so it needs approval first.
    assert verdict.needs_approval
    client.approve(turn, verdict.prompt.args_digest, channel="test")

    verdict = client.authorize(
        tool="fs.write",
        args={"path": str(config.roots[0] / "brand_new.txt"), "content": "x"},
        turn_id=turn, origin=Origin.USER_DIRECTED, path_args=("path",),
        writes=True,
    )
    assert verdict.granted
    assert client.redeem(verdict.handle).facts("path").tail_exists is False


# -- the client cannot assert authorization ------------------------------


def test_a_client_cannot_invent_a_verdict(client, config):
    """A forged local Verdict buys nothing: redemption is the gate, and the
    handle it names does not exist on the service."""
    from jarvis.service.protocol import Verdict

    forged = Verdict(granted=True, handle=new_handle(), tier="auto")
    with pytest.raises(ProtocolError):
        client.redeem(forged.handle)


def test_authorize_or_raise_restores_in_process_semantics(client, config):
    grant = client.authorize_or_raise(
        tool="fs.read", args={"path": str(config.roots[0] / "notes.md")},
        turn_id=client.begin_turn(user_present=True),
        origin=Origin.USER_DIRECTED, path_args=("path",),
    )
    assert grant.tier is Tier.AUTO
    assert grant.consume()["path"].endswith("notes.md")


def test_authorize_or_raise_propagates_a_denial(client, config, workspace):
    from jarvis.errors import Denied

    with pytest.raises(Denied, match="outside every declared root"):
        client.authorize_or_raise(
            tool="fs.read", args={"path": str(workspace["outside"] / "secret.txt")},
            turn_id=client.begin_turn(user_present=True),
            origin=Origin.USER_DIRECTED, path_args=("path",),
        )


# -- properties of HandleTable itself ------------------------------------
#
# The tests above go through the service, which means several independent
# mechanisms are in play at once. Mutation showed two of them were passing for
# a reason other than the one their name claims, so these exercise the table
# directly with nothing else in the way.


def make_table():
    from jarvis.service.handles import HandleTable
    return HandleTable(ttl=60.0)


class FakeGrant:
    """Stands in for a Grant with no consume-once behaviour of its own.

    `Grant.consume()` has its own replay check, so a service-level test of
    "a handle redeems once" passes even when the handle table's check is
    removed — the Grant refuses second. That is real defence in depth and it
    is also why the table needs testing without it.
    """

    def __init__(self):
        self.tool = "fake.tool"
        self.consumed = 0

    def consume(self):
        self.consumed += 1
        return {}


def test_the_table_itself_refuses_a_second_redemption():
    """Isolates the handle table's single-use check from Grant.consume."""
    from jarvis.service.handles import RedemptionError

    table = make_table()
    handle = table.issue(FakeGrant(), connection_id=1)
    assert table.redeem(handle, connection_id=1) is not None

    with pytest.raises(RedemptionError) as caught:
        table.redeem(handle, connection_id=1)
    # The specific reason lives on `.audit_reason`; `str(exc)` is generic on
    # purpose so the client learns nothing it could probe with.
    assert "already redeemed" in caught.value.audit_reason
    assert str(caught.value) == "handle is not redeemable"


def test_the_table_itself_refuses_a_foreign_connection():
    from jarvis.service.handles import RedemptionError

    table = make_table()
    handle = table.issue(FakeGrant(), connection_id=1)
    with pytest.raises(RedemptionError) as caught:
        table.redeem(handle, connection_id=2)
    assert "connection" in caught.value.audit_reason
    assert str(caught.value) == "handle is not redeemable"
    assert table.redeem(handle, connection_id=1) is not None


def test_dropping_a_connection_frees_its_handles():
    """Memory hygiene, and honest about being only that.

    Security-wise this is *subsumed* by connection binding: connection ids are
    monotonic, so a later client never reuses a departed one's id and could
    not redeem its handles anyway. Removing `drop_connection` kills no
    security test — verified by mutation. What it prevents is dead
    authorizations accumulating until their TTL expires.
    """
    table = make_table()
    for _ in range(5):
        table.issue(FakeGrant(), connection_id=7)
    table.issue(FakeGrant(), connection_id=8)
    assert len(table) == 6

    assert table.drop_connection(7) == 5
    assert len(table) == 1


def test_an_expired_handle_is_refused():
    from jarvis.service.handles import HandleTable, RedemptionError

    table = HandleTable(ttl=-1.0)
    handle = table.issue(FakeGrant(), connection_id=1)
    with pytest.raises(RedemptionError):
        table.redeem(handle, connection_id=1)


def test_revoke_all_clears_live_and_tombstoned_alike():
    table = make_table()
    live = table.issue(FakeGrant(), connection_id=1)
    spent = table.issue(FakeGrant(), connection_id=1)
    table.redeem(spent, connection_id=1)

    assert table.revoke_all() == 2
    assert len(table) == 0
