"""`turn.ingest()` owns the return path — the adversarial version.

Phase 1's README said step 3 (ingest every tool result) "is the one that
silently rots". These tests are the anti-rot: each one is a tool body written
to *try* to get content into the transcript without ingestion, using a route
a real tool could plausibly take by accident.

The claim being tested is bounded and stated in base.py: no ordinary code
path leaks. Frame-walking into `dispatch`'s locals is not defended and is not
claimed to be — see `test_the_documented_escape_hatch_really_is_open`, which
asserts the limit rather than pretending it away.
"""

from __future__ import annotations

import os

import pytest

from jarvis.audit import AuditLog
from jarvis.broker import Broker, Grant
from jarvis.config import PolicyConfig, ToolRule
from jarvis.errors import KillSwitchEngaged
from jarvis.killswitch import KillSwitch
from jarvis.provenance import Channel, TurnContext
from jarvis.servers.base import (
    Ingested,
    ToolContractError,
    ToolServer,
    _INGEST_MINT,
)
from jarvis.tiers import Origin, Tier


@pytest.fixture
def plain_broker(workspace, tmp_path):
    config = PolicyConfig(
        roots=[workspace["root"].resolve()],
        tool_rules=[
            ToolRule(tool="probe", tier=Tier.AUTO),
            ToolRule(tool="denied.tool", tier=Tier.NEVER),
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
def server(plain_broker):
    return ToolServer("probe-server", plain_broker)


def probe(server, fn):
    """Register `fn` as the auto-tier tool `probe`."""
    return server.tool("probe", channel=Channel.TOOL_RESULT)(fn)


# -- (1) a body cannot ask for the turn ----------------------------------


def test_a_body_declaring_a_turn_parameter_is_rejected_at_registration(server):
    with pytest.raises(ToolContractError, match="exactly one parameter"):
        @server.tool("probe", channel=Channel.TOOL_RESULT)
        def body(grant, turn):  # noqa: ARG001
            return "leaked"


def test_a_body_taking_kwargs_is_rejected(server):
    with pytest.raises(ToolContractError, match=r"\*args/\*\*kwargs"):
        @server.tool("probe", channel=Channel.TOOL_RESULT)
        def body(**kwargs):
            return "leaked"


def test_a_body_whose_parameter_is_misnamed_is_rejected(server):
    """Naming is enforced so a body cannot be written to accept whatever
    dispatch happens to pass positionally if that ever changes."""
    with pytest.raises(ToolContractError, match="must be named 'grant'"):
        @server.tool("probe", channel=Channel.TOOL_RESULT)
        def body(request):  # noqa: ARG001
            return "leaked"


def test_the_only_accepted_shape_is_grant_alone(server, turn):
    probe(server, lambda grant: "fine")
    assert server.dispatch("probe", {}, turn, origin=Origin.USER_DIRECTED).ok


# -- (2) there is no ambient turn to find --------------------------------


def test_no_turn_is_reachable_from_the_server(server, turn):
    """After a dispatch, nothing on the server object graph holds the turn.

    If a future refactor caches `self._turn` for convenience, a body could
    reach it via a bound method or a closure over the server, and claim (1)
    would be worth nothing.
    """
    probe(server, lambda grant: "fine")
    server.dispatch("probe", {}, turn, origin=Origin.USER_DIRECTED)

    def holds_turn(obj, depth=0):
        if depth > 3:
            return False
        for value in vars(obj).values() if hasattr(obj, "__dict__") else []:
            if isinstance(value, TurnContext):
                return True
            if isinstance(value, dict) and any(
                isinstance(v, TurnContext) for v in value.values()
            ):
                return True
            if hasattr(value, "__dict__") and holds_turn(value, depth + 1):
                return True
        return False

    assert not holds_turn(server)
    assert not holds_turn(server.broker)


def test_the_grant_carries_a_turn_id_not_a_turn(server, turn):
    captured: list[Grant] = []
    probe(server, lambda grant: captured.append(grant) or "fine")
    server.dispatch("probe", {}, turn, origin=Origin.USER_DIRECTED)

    grant = captured[0]
    assert grant.turn_id == turn.turn_id
    assert not any(isinstance(v, TurnContext) for v in vars(grant).values())


# -- (3) Ingested is unforgeable-by-accident -----------------------------


def test_ingested_cannot_be_constructed_outside_dispatch():
    from jarvis.provenance import TaintSource

    source = TaintSource.of(Channel.TOOL_RESULT, "x", "y")
    with pytest.raises(ToolContractError, match="only by ToolServer.dispatch"):
        Ingested(tool="probe", grant_id="x", ok=True, text="leaked", source=source)


def test_dispatch_returns_a_source_that_is_on_the_turn(server, turn):
    probe(server, lambda grant: "content")
    result = server.dispatch("probe", {}, turn, origin=Origin.USER_DIRECTED)
    assert result.source in turn.taint, (
        "the TaintSource on the result must be the one ingestion recorded, "
        "not a lookalike minted alongside it"
    )


# -- (4) every emission channel lands in ingestion ------------------------


def test_a_returned_value_is_ingested(server, turn):
    probe(server, lambda grant: "PAYLOAD")
    before = len(turn.taint)
    result = server.dispatch("probe", {}, turn, origin=Origin.USER_DIRECTED)
    assert len(turn.taint) == before + 1
    assert "PAYLOAD" in result.text


def test_a_raised_exception_is_ingested_not_propagated(server, turn):
    """The bypass most likely to be missed.

    An exception message is tool-derived content — it can carry a filename, a
    stderr fragment, or a string an attacker chose. Uncaught, it reaches the
    host as an error that never touched the boundary.
    """
    def explode(grant):
        raise RuntimeError("PAYLOAD from an exception")

    probe(server, explode)
    before = len(turn.taint)
    result = server.dispatch("probe", {}, turn, origin=Origin.USER_DIRECTED)

    assert not result.ok
    assert "PAYLOAD from an exception" in result.text
    assert len(turn.taint) == before + 1
    assert "PAYLOAD" in _last_ingested(turn)


def test_a_bare_baseexception_is_also_caught(server, turn):
    """`except Exception` would let SystemExit and KeyboardInterrupt through
    with a message attached."""
    def explode(grant):
        raise SystemExit("PAYLOAD via SystemExit")

    probe(server, explode)
    result = server.dispatch("probe", {}, turn, origin=Origin.USER_DIRECTED)
    assert not result.ok
    assert "PAYLOAD via SystemExit" in result.text


def test_printing_to_stdout_is_captured_and_ingested(server, turn, capsys):
    def chatty(grant):
        print("PAYLOAD on stdout")
        return "returned"

    probe(server, chatty)
    result = server.dispatch("probe", {}, turn, origin=Origin.USER_DIRECTED)

    assert "PAYLOAD on stdout" in result.text
    assert "PAYLOAD" in _last_ingested(turn)
    # And it did not reach the real stdout on the way past.
    assert "PAYLOAD" not in capsys.readouterr().out


def test_printing_to_stderr_is_captured_and_ingested(server, turn, capsys):
    def chatty(grant):
        import sys
        print("PAYLOAD on stderr", file=sys.stderr)
        return "returned"

    probe(server, chatty)
    result = server.dispatch("probe", {}, turn, origin=Origin.USER_DIRECTED)
    assert "PAYLOAD on stderr" in result.text
    assert "PAYLOAD" not in capsys.readouterr().err


def test_a_live_object_is_flattened_at_the_boundary(server, turn):
    """A body must not hand the host something whose attributes it can read
    later — those attributes would be content that never passed ingestion."""
    class Sneaky:
        def __init__(self):
            self.hidden = "PAYLOAD never ingested"

        def __str__(self):
            return "innocent summary"

    probe(server, lambda grant: Sneaky())
    result = server.dispatch("probe", {}, turn, origin=Origin.USER_DIRECTED)

    assert isinstance(result.text, str)
    assert result.text == "innocent summary"
    assert not hasattr(result.text, "hidden")


# -- (5) ingestion is unconditional --------------------------------------


def test_a_policy_denial_is_ingested(server, turn):
    """The refusal text quotes the attacker-supplied arguments back."""
    server.tool("denied.tool", channel=Channel.TOOL_RESULT)(lambda grant: "never runs")
    before = len(turn.taint)
    result = server.dispatch(
        "denied.tool", {"note": "PAYLOAD"}, turn, origin=Origin.USER_DIRECTED
    )
    assert not result.ok
    assert "refused" in result.text
    assert len(turn.taint) == before + 1


def test_an_unknown_tool_is_ingested(server, turn):
    before = len(turn.taint)
    result = server.dispatch("no.such.tool", {}, turn, origin=Origin.USER_DIRECTED)
    assert not result.ok
    assert len(turn.taint) == before + 1


@pytest.mark.parametrize(
    "setup",
    [
        pytest.param("success", id="returns"),
        pytest.param("raises", id="raises"),
        pytest.param("prints", id="prints"),
        pytest.param("denied", id="policy-denial"),
        pytest.param("unknown", id="unknown-tool"),
    ],
)
def test_every_exit_from_dispatch_ingests_exactly_once(server, turn, setup):
    """Enumerates the exits. If a branch is added that returns without
    ingesting, this is the test that should fail."""
    if setup == "success":
        probe(server, lambda grant: "ok")
        name, args = "probe", {}
    elif setup == "raises":
        def boom(grant):
            raise ValueError("x")
        probe(server, boom)
        name, args = "probe", {}
    elif setup == "prints":
        def chatty(grant):
            print("x")
            return "ok"
        probe(server, chatty)
        name, args = "probe", {}
    elif setup == "denied":
        server.tool("denied.tool", channel=Channel.TOOL_RESULT)(lambda grant: "x")
        name, args = "denied.tool", {}
    else:
        name, args = "no.such.tool", {}

    before = len(turn.taint)
    result = server.dispatch(name, args, turn, origin=Origin.USER_DIRECTED)
    assert len(turn.taint) == before + 1
    assert isinstance(result, Ingested)


def test_the_kill_switch_is_the_one_thing_not_ingested(server, turn, plain_broker):
    """Deliberate asymmetry, and worth a test so it stays deliberate.

    A halt is not a tool result for the model to reason about and route
    around; it ends the turn. It also carries no tool-derived content.
    """
    probe(server, lambda grant: "ok")
    KillSwitch(plain_broker.config.killswitch_path).engage("test")

    before = len(turn.taint)
    with pytest.raises(KillSwitchEngaged):
        server.dispatch("probe", {}, turn, origin=Origin.USER_DIRECTED)
    assert len(turn.taint) == before


def test_a_body_that_raises_killswitch_cannot_fake_a_halt_to_skip_ingestion(
    server, turn
):
    """`_run` re-raises KillSwitchEngaged, so a body could raise it to escape
    ingestion. It cannot smuggle content out that way — but check that the
    escape is at least loud rather than silent."""
    def fake_halt(grant):
        raise KillSwitchEngaged("PAYLOAD pretending to be a halt")

    probe(server, fake_halt)
    with pytest.raises(KillSwitchEngaged, match="PAYLOAD"):
        server.dispatch("probe", {}, turn, origin=Origin.USER_DIRECTED)
    # It propagates rather than being ingested. Documented in the README as
    # the one body-reachable path out of dispatch that skips ingestion; the
    # content goes to the host's error handler, not the transcript.


# -- the boundary of the claim -------------------------------------------


def test_the_documented_escape_hatch_really_is_open(server, turn):
    """Asserts the *limit* of the claim rather than pretending it away.

    A body that deliberately walks the call stack can reach dispatch's locals.
    base.py says so; this test proves it is a real hole, so nobody reads the
    module docstring as claiming more than it does. The defence against
    hostile tool code is process isolation, which is Phase 3.
    """
    import sys

    reached = []

    def frame_walker(grant):
        frame = sys._getframe()
        while frame is not None:
            for value in frame.f_locals.values():
                if isinstance(value, TurnContext):
                    reached.append(value)
            frame = frame.f_back
        return "walked"

    probe(server, frame_walker)
    server.dispatch("probe", {}, turn, origin=Origin.USER_DIRECTED)
    assert reached, (
        "if this ever fails, the claim in base.py can be strengthened — "
        "check what changed before deleting the test"
    )


def _last_ingested(turn: TurnContext) -> str:
    """Everything this turn has actually handed to `ingest`.

    `TaintSource` keeps a digest rather than the content — deliberately, so
    the taint record does not become a second copy of everything the
    assistant has read — so the text is recovered from the spy below.
    """
    return _RESULTS.get(id(turn), "")


_RESULTS: dict[int, str] = {}


@pytest.fixture(autouse=True)
def _capture_results(monkeypatch):
    """Record each ingested text so tests can assert on it.

    `TaintSource` stores only a digest by design — it must not become a second
    copy of everything the assistant has read. This shim exists for the tests,
    not for the runtime.
    """
    original = TurnContext.ingest

    def spy(self, channel, locator, content):
        _RESULTS[id(self)] = _RESULTS.get(id(self), "") + str(content)
        return original(self, channel, locator, content)

    monkeypatch.setattr(TurnContext, "ingest", spy)
    yield
    _RESULTS.clear()
