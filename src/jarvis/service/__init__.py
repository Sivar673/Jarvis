"""The broker as a service: one audit writer, one session, one taint store.

    from jarvis.service.server import BrokerService
    from jarvis.service.client import BrokerClient

    service = BrokerService(config)
    with service.running() as address:
        client = BrokerClient(address)
        turn = client.begin_turn(user_present=True)
        verdict = client.authorize(tool="fs.read", args={...}, turn_id=turn)

Phase 2's three cross-process defects were one defect — shared state living in
whichever process touched it first. See server.py for the argument and
handles.py for what replaced the type system across a wire.
"""

from __future__ import annotations
