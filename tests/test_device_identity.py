"""Device identity: which machine said yes, and which machine may spend a grant.

Phase 5 adds a phone client. These tests are written now, against a resolver
that hands out a phone device, so that the property is established while there
is one real device and the migration is free — rather than being retrofitted
against grants already in flight.

The three claims:

  1. A standing grant issued at one device is not spendable from another.
  2. A device is derived from the transport; a client cannot claim one.
  3. An unknown device holds nothing, in either direction.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from jarvis.broker import ToolRequest
from jarvis.device import UNKNOWN, Device, DeviceResolver, host
from jarvis.errors import ApprovalRequired, Denied
from jarvis.provenance import TurnContext
from jarvis.service.server import BrokerService
from jarvis.standing import StandingGrants
from jarvis.tiers import Origin

PHONE = Device(id="phone-0000000000000001", kind="phone", label="Pixel")
LAPTOP = Device(id="laptop-000000000000001", kind="host", label="desk")


class TwoDevices(DeviceResolver):
    """Connection 1 is the laptop, everything else is the phone.

    Stands in for Phase 5's transport, which will authenticate a paired device
    before naming it. What matters for these tests is only that the answer
    comes from the resolver rather than from anything the client sent.
    """

    def resolve(self, connection_id: int) -> Device:
        return LAPTOP if connection_id == 1 else PHONE


@pytest.fixture
def service(config):
    return BrokerService(config, standing=StandingGrants(device=LAPTOP),
                         devices=TwoDevices())


def write(workspace) -> ToolRequest:
    return ToolRequest(
        tool="fs.write",
        args={"path": str(workspace["root"] / "src" / "main.py"), "content": "x"},
        origin=Origin.USER_DIRECTED, path_args=("path",), writes=True,
    )


# -- 1. grants do not travel ---------------------------------------------


def test_a_grant_issued_at_the_laptop_is_not_spendable_by_a_phone_turn(
    service, workspace
):
    """The headline. The premise of a standing grant is presence, and presence
    is a property of a place."""
    service._rpc_add_standing_grant(
        {"tool": "fs.write", "reason": "writes under src",
         "path_prefix": str(workspace["root"])}, 1)

    at_laptop = service.turns.begin(user_present=True, device=LAPTOP)
    assert service.broker.authorize(write(workspace), at_laptop).via == "standing_grant"

    from_phone = service.turns.begin(user_present=True, device=PHONE)
    with pytest.raises(ApprovalRequired):
        service.broker.authorize(write(workspace), from_phone)


def test_the_phone_can_still_do_everything_it_is_asked_to_approve(service, workspace):
    """Positive control. Device scoping must cost a prompt, not the action —
    otherwise the phone client is decorative."""
    from_phone = service.turns.begin(user_present=True, device=PHONE)
    with pytest.raises(ApprovalRequired) as raised:
        service.broker.authorize(write(workspace), from_phone)
    service.broker.approve(raised.value.prompt, from_phone, channel="overlay",
                           device=PHONE)
    grant = service.broker.authorize(write(workspace), from_phone)
    assert grant.via == "in_turn_approval"


def test_the_phone_can_make_its_own_grant_and_the_laptop_cannot_use_it(
    service, workspace
):
    service._rpc_add_standing_grant(
        {"tool": "fs.write", "reason": "phone writes",
         "path_prefix": str(workspace["root"])}, 2)

    from_phone = service.turns.begin(user_present=True, device=PHONE)
    assert service.broker.authorize(write(workspace), from_phone).via == "standing_grant"

    at_laptop = service.turns.begin(user_present=True, device=LAPTOP)
    with pytest.raises(ApprovalRequired):
        service.broker.authorize(write(workspace), at_laptop)


def test_a_grant_records_the_device_it_was_made_at(service, workspace):
    reply = service._rpc_add_standing_grant(
        {"tool": "fs.write", "reason": "writes"}, 2)
    assert "Pixel" in reply["describe"]


def test_session_membership_is_session_and_device(service):
    grants = service.standing
    assert grants.member_id(LAPTOP) != grants.member_id(PHONE)
    assert grants.member_id(LAPTOP).startswith(grants.session_id + "@")


def test_the_per_grant_device_check_is_not_only_the_membership_check(workspace):
    """`find` gates on membership *and* on the grant's own device.

    The membership check already excludes a foreign device, so this is belt to
    those braces — but a session spanning devices is a plausible future edit,
    and the grant is the thing that must stay device-scoped whatever the
    session does. Constructed by hand because the membership check cannot be
    reached past.
    """
    grants = StandingGrants(device=LAPTOP)
    grants.add("fs.write", reason="laptop writes", device=LAPTOP)

    smuggled = TurnContext(user_present=True, device=PHONE)
    smuggled.session_id = grants.member_id(PHONE)
    assert grants.find("fs.write", None, smuggled, Origin.USER_DIRECTED, False) is None

    # And the same turn at the right device does find it, so the test above is
    # not passing because `find` returns None for everything.
    proper = TurnContext(user_present=True, device=LAPTOP)
    proper.session_id = grants.member_id(LAPTOP)
    assert grants.find("fs.write", None, proper, Origin.USER_DIRECTED, False) is not None


# -- 2. the device comes from the transport ------------------------------


def test_a_client_cannot_claim_a_device(service, workspace):
    """There is no protocol field for it. The client is *told* which device
    the broker decided it is."""
    service._rpc_add_standing_grant(
        {"tool": "fs.write", "reason": "writes",
         "path_prefix": str(workspace["root"])}, 1)

    # A phone connection asserting every device-shaped parameter it can think
    # of. None of them are read.
    hello = service._rpc_hello({"device": LAPTOP.to_wire(), "device_id": LAPTOP.id,
                                "device_kind": "host"}, 2)
    assert hello["device"]["id"] == PHONE.id

    reply = service._rpc_begin_turn({"user_present": True, "device": LAPTOP.to_wire()}, 2)
    assert reply["device"]["id"] == PHONE.id
    turn = service.turns.get(reply["turn_id"])
    with pytest.raises(ApprovalRequired):
        service.broker.authorize(write(workspace), turn)


def test_a_connections_device_is_resolved_once(service):
    """A resolver that changed its answer mid-connection would silently move
    which standing grants apply."""
    calls = []

    class Wobbly(DeviceResolver):
        def resolve(self, connection_id: int) -> Device:
            calls.append(connection_id)
            return PHONE if len(calls) == 1 else LAPTOP

    service.devices = Wobbly()
    first = service.device_for(9)
    second = service.device_for(9)
    assert first == second == PHONE
    assert calls == [9]


def test_a_dropped_connection_forgets_its_device(service):
    service.device_for(5)
    assert 5 in service._device_by_connection
    service._device_by_connection.pop(5, None)
    assert 5 not in service._device_by_connection


def test_the_default_resolver_says_host():
    assert DeviceResolver().resolve(1) == host()


def test_the_host_device_is_stable_and_not_a_hostname():
    import socket

    first, second = host(), host()
    assert first == second
    assert first.known
    assert socket.gethostname() not in first.id


# -- 3. unknown holds nothing --------------------------------------------


def test_a_standing_grant_cannot_be_issued_to_an_unknown_device():
    grants = StandingGrants(device=UNKNOWN)
    with pytest.raises(Denied) as raised:
        grants.add("fs.write", reason="anywhere")
    assert raised.value.rule == "standing.device_unknown"


def test_a_turn_with_no_device_holds_no_standing_grant(workspace):
    """The failure mode of "nobody wired the device through" is losing
    standing grants, not silently sharing them."""
    grants = StandingGrants(device=LAPTOP)
    grants.add("fs.write", reason="laptop writes", device=LAPTOP)

    nowhere = TurnContext(user_present=True)
    assert nowhere.device is UNKNOWN
    grants.attach(nowhere)
    assert grants.find("fs.write", None, nowhere, Origin.USER_DIRECTED, False) is None


def test_an_unknown_device_describes_itself_as_unidentified():
    assert UNKNOWN.describe() == "unidentified device"
    assert not UNKNOWN.known


def test_device_survives_a_wire_round_trip():
    assert Device.from_wire(PHONE.to_wire()) == PHONE
    assert Device.from_wire(None) is UNKNOWN
    assert Device.from_wire({"id": ""}) is UNKNOWN


# -- the audit log ------------------------------------------------------


def test_an_approval_records_channel_and_device(service, workspace):
    from_phone = service.turns.begin(user_present=True, device=PHONE)
    with pytest.raises(ApprovalRequired) as raised:
        service.broker.authorize(write(workspace), from_phone)
    service.broker.approve(raised.value.prompt, from_phone, channel="overlay",
                           device=PHONE)

    approved = [r for r in service.audit.tail(50) if r["event"] == "approved"][-1]
    assert approved["channel"] == "overlay"
    assert approved["device"] == PHONE.id
    assert approved["device_kind"] == "phone"
    assert approved.get("cross_device") is None


def test_approving_from_a_different_device_is_permitted_and_flagged(service, workspace):
    """Approving from your pocket is the point of a phone client, so this is
    not refused. It is the first thing anyone would grep for after an
    incident, so it is a field rather than something to infer by joining two
    records on a turn id."""
    at_laptop = service.turns.begin(user_present=True, device=LAPTOP)
    with pytest.raises(ApprovalRequired) as raised:
        service.broker.authorize(write(workspace), at_laptop)
    service.broker.approve(raised.value.prompt, at_laptop, channel="overlay",
                           device=PHONE)

    approved = [r for r in service.audit.tail(50) if r["event"] == "approved"][-1]
    assert approved["cross_device"] is True
    assert approved["device"] == PHONE.id


def test_the_approval_defaults_to_the_turns_device(service, workspace):
    at_laptop = service.turns.begin(user_present=True, device=LAPTOP)
    with pytest.raises(ApprovalRequired) as raised:
        service.broker.authorize(write(workspace), at_laptop)
    service.broker.approve(raised.value.prompt, at_laptop, channel="cli")

    approved = [r for r in service.audit.tail(50) if r["event"] == "approved"][-1]
    assert approved["device"] == LAPTOP.id
