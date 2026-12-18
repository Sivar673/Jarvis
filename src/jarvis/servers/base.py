"""The MCP server base class, and the single return path out of a tool.

Phase 1's README named the thing that silently rots: if one tool returns
output without ingesting it, that content becomes invisible to the trust
boundary and can steer a confirm-tier action without ever raising the taint
warning. "Remember to call `turn.ingest()`" is not a mechanism. This module
is the mechanism.

## The claim

A tool body cannot put a byte into the transcript except through
`turn.ingest()`. Not "should not" — cannot, without editing this file (which
is a protected path, see selfprotect.py).

## Why, structurally

**1. A tool body's signature is `(grant: Grant) -> Any`, checked at
registration.** `@server.tool()` inspects the function and refuses anything
else. A body cannot declare a `turn`, `transcript`, or `server` parameter
because registration raises at import time — the server will not start. So
the body has no reference to the turn to misuse.

**2. There is no ambient turn to find.** No module global, no `self._turn`,
no contextvar. The `TurnContext` exists only as a parameter on `dispatch`'s
stack frame. A body cannot import its way to it. `Grant` carries `turn_id`, a
string, not the turn.

**3. `dispatch` is the sole producer of `Ingested`, and `Ingested` is the
sole type a host may transcribe.** Construction requires a sentinel private
to this module.

**4. Every channel a body could emit on lands in ingestion.** This is the part
that takes actual work, because "return a value" is not the only way out of a
function:

    return value       coerced to text, ingested. The coercion matters: a body
                       cannot smuggle a live object past the boundary and have
                       the host read attributes off it later.

    raise Exception    caught here. The message is tool-derived content — an
                       exception carrying a filename, a stderr fragment, or an
                       attacker-controlled string is exactly as capable of
                       steering the model as a return value. It is ingested
                       with the same channel, then reported. Uncaught, it
                       would reach the host as an error string that never
                       touched the boundary. This is the bypass most likely to
                       be missed in review.

    print(...)         `sys.stdout` and `sys.stderr` are redirected for the
                       duration of the body. Anything written is appended to
                       the ingested text.

    os.write(1, ...)   below Python's stdout, so redirection does not catch
                       it. Handled one layer down: `stdio.py` moves the
                       JSON-RPC stream to a private fd at startup and points
                       fd 1 at stderr, so a raw fd write cannot reach the
                       protocol channel at all. See that module.

**5. Ingestion is unconditional and precedes the result.** `dispatch` ingests
before it returns, on every path including failure. There is no branch where
a result exists but ingestion was skipped — including when the broker denies
the call, where the denial reason is itself ingested.

## What this does not claim

A body can still `import jarvis.servers.base` and read the sentinel, or walk
`sys._getframe(1)` up into `dispatch`'s locals. Python has no enforcement
boundary inside a process and pretending otherwise would be theatre. The
claim is that no *ordinary* code path leaks — that a tool author cannot
bypass ingestion by writing normal code, forgetting something, or being
careless. Bypassing takes deliberate frame-walking, which is visible in
review and is not what "forgot to ingest" looks like.

The real boundary for hostile tool code is process isolation, and that is a
Phase 3 sandbox question, not a Python one.
"""

from __future__ import annotations

import contextlib
import inspect
import io
from dataclasses import dataclass, field
from typing import Any, Callable

from jarvis.broker import Broker, Grant, ToolRequest
from jarvis.errors import ApprovalRequired, Denied, JarvisError, KillSwitchEngaged
from jarvis.provenance import Channel, TaintSource, TurnContext
from jarvis.tiers import Origin

ToolBody = Callable[[Grant], Any]

_INGEST_MINT = object()
"""Private to this module. `Ingested.__post_init__` requires it."""

MAX_RESULT_BYTES = 256_000


class ToolContractError(JarvisError):
    """A tool was registered with a shape the base class will not dispatch.

    Raised at registration — i.e. at import — so a bad tool stops the server
    from starting rather than failing on the call that happens to exercise it.
    """


@dataclass(frozen=True)
class Ingested:
    """A tool result that has provably passed through `turn.ingest()`.

    The only type a host may put in the transcript. It carries the
    `TaintSource` minted by ingestion, so "was this ingested?" is answerable
    by looking at the value rather than by trusting the code that produced it.
    """

    tool: str
    grant_id: str
    ok: bool
    text: str
    source: TaintSource
    refusal: str = ""
    """Why this was refused, as a category: "approval", "denied", or "".

    `dispatch` ingests refusals rather than raising them, which is correct —
    the refusal text quotes tool arguments and belongs in the transcript like
    any other observation. But it left callers with no way to tell "the user
    must approve this" from "policy forbids this" except by matching on the
    message string, and a UI that decides whether to show an approval dialog
    by `str.startswith` breaks the first time a message is reworded."""

    _mint: Any = None

    def __post_init__(self) -> None:
        if self._mint is not _INGEST_MINT:
            raise ToolContractError(
                "Ingested is constructible only by ToolServer.dispatch; a result "
                "reaching the transcript by any other route has not been ingested"
            )


@dataclass(frozen=True)
class ToolSpec:
    """Everything about a tool that the *server* decides, not the tool.

    `path_args` and `writes` live here rather than being returned by the body,
    so a tool cannot understate what it does in order to get a softer tier.
    The body never constructs its own ToolRequest.
    """

    name: str
    body: ToolBody
    channel: Channel
    path_args: tuple[str, ...] = ()
    writes: bool = False
    redact_args: tuple[str, ...] = ()
    """Args whose values must not reach the audit log. See broker.ToolRequest."""

    description: str = ""
    schema: dict[str, Any] = field(default_factory=dict)


def _require_grant_only_signature(name: str, fn: ToolBody) -> None:
    """Reject any body that asks for more than a Grant.

    This is check (1) from the module docstring, and it is the load-bearing
    half of "a body has no reference to the turn": if it cannot name it as a
    parameter and cannot import it, it does not have it.
    """
    try:
        signature = inspect.signature(fn)
    except (TypeError, ValueError):  # pragma: no cover - builtins
        raise ToolContractError(f"{name}: cannot inspect signature") from None

    params = list(signature.parameters.values())
    if len(params) != 1:
        raise ToolContractError(
            f"{name}: a tool body takes exactly one parameter, the Grant; got "
            f"{[p.name for p in params]}. Tools receive authorization, never a "
            f"request, a turn, or the server."
        )
    only = params[0]
    if only.kind in (only.VAR_POSITIONAL, only.VAR_KEYWORD):
        raise ToolContractError(
            f"{name}: *args/**kwargs would let dispatch pass anything in later; "
            f"declare the Grant explicitly"
        )
    if only.name != "grant":
        raise ToolContractError(
            f"{name}: the parameter must be named 'grant', got {only.name!r}"
        )


class ToolServer:
    """Base class for every Jarvis MCP server.

    Subclasses register tools and implement nothing else that touches the
    return path. `dispatch` is final in spirit: overriding it is how you would
    break the boundary, so the tests assert no subclass does.
    """

    def __init__(self, name: str, broker: Broker):
        self.name = name
        self.broker = broker
        self._tools: dict[str, ToolSpec] = {}
        # Deliberately absent: any attribute holding a TurnContext. See
        # test_no_turn_is_reachable_from_the_server.

    # -- registration ----------------------------------------------------

    def tool(
        self,
        name: str,
        *,
        channel: Channel,
        path_args: tuple[str, ...] = (),
        writes: bool = False,
        redact_args: tuple[str, ...] = (),
        description: str = "",
        schema: dict[str, Any] | None = None,
    ) -> Callable[[ToolBody], ToolBody]:
        def register(fn: ToolBody) -> ToolBody:
            _require_grant_only_signature(name, fn)
            if name in self._tools:
                raise ToolContractError(f"{name}: already registered")
            self._tools[name] = ToolSpec(
                name=name,
                body=fn,
                channel=channel,
                path_args=path_args,
                writes=writes,
                redact_args=redact_args,
                description=description,
                schema=schema or {},
            )
            return fn

        return register

    def manifest(self) -> list[dict[str, Any]]:
        """MCP `tools/list` payload."""
        return [
            {
                "name": spec.name,
                "description": spec.description,
                "inputSchema": spec.schema
                or {"type": "object", "properties": {}, "additionalProperties": True},
            }
            for spec in self._tools.values()
        ]

    # -- the chokepoint --------------------------------------------------

    def dispatch(
        self,
        name: str,
        args: dict[str, Any],
        turn: TurnContext,
        *,
        origin: Origin = Origin.INFERRED,
        tainted_args: frozenset[str] = frozenset(),
    ) -> Ingested:
        """Authorize, execute, ingest, return. In that order, always.

        The only public way to run a tool, and the only producer of Ingested.
        `turn` is a parameter and stays one — it is never stored on self.
        """
        spec = self._tools.get(name)
        if spec is None:
            # Not a Denied: an unknown tool never reached policy at all, and
            # calling it a policy denial would be a lie in the audit log.
            return self._ingest(
                turn, spec=None, name=name, grant_id="-", ok=False,
                text=f"no such tool: {name}",
            )

        request = ToolRequest(
            tool=spec.name,
            args=args,
            origin=origin,
            path_args=spec.path_args,
            writes=spec.writes,
            redact_args=spec.redact_args,
            tainted_args=tainted_args,
        )

        try:
            grant = self.broker.authorize(request, turn)
        except KillSwitchEngaged:
            # Deliberately re-raised, not ingested. A halt is not a tool
            # result the model should reason about and possibly work around;
            # it ends the turn.
            raise
        except (ApprovalRequired, Denied) as exc:
            # Ingested, because the refusal text quotes tool arguments —
            # attacker-supplied paths included — and it is about to enter the
            # model's context like any other observation. The *category* is
            # carried structurally so a caller does not have to parse the text.
            return self._ingest(
                turn, spec=spec, name=name, grant_id="-", ok=False,
                text=f"refused: {exc}",
                refusal="approval" if isinstance(exc, ApprovalRequired) else "denied",
            )

        raw, ok = self._run(spec, grant)
        return self._ingest(
            turn, spec=spec, name=name, grant_id=grant.grant_id, ok=ok, text=raw
        )

    def _run(self, spec: ToolSpec, grant: Grant) -> tuple[str, bool]:
        """Execute the body with every emission channel captured.

        Returns (text, ok). Never raises for a body-level failure: an escaping
        exception would carry tool-derived text to the host without ingestion,
        which is the bypass this whole module exists to close.
        """
        out, err = io.StringIO(), io.StringIO()
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                returned = spec.body(grant)
            ok = True
            body_text = _coerce(returned)
        except KillSwitchEngaged:
            raise
        except BaseException as exc:  # noqa: BLE001 - deliberate; see docstring
            ok = False
            body_text = f"{type(exc).__name__}: {exc}"

        stray = out.getvalue() + err.getvalue()
        if stray:
            # A tool that printed. Kept rather than dropped, because dropping
            # it would hide a misbehaving tool, and it is ingested like the
            # rest so it cannot steer anything unnoticed.
            body_text = f"{body_text}\n[stdout/stderr from {spec.name}]\n{stray}"
        return body_text, ok

    def _ingest(
        self,
        turn: TurnContext,
        *,
        spec: ToolSpec | None,
        name: str,
        grant_id: str,
        ok: bool,
        text: str,
        refusal: str = "",
    ) -> Ingested:
        """The one place a TaintSource is minted for a tool result."""
        if len(text) > MAX_RESULT_BYTES:
            text = text[:MAX_RESULT_BYTES] + f"\n…[truncated at {MAX_RESULT_BYTES}]"
        channel = spec.channel if spec is not None else Channel.TOOL_RESULT
        source = turn.ingest(channel, f"{self.name}:{name}", text)
        return Ingested(
            tool=name,
            grant_id=grant_id,
            ok=ok,
            text=text,
            source=source,
            refusal=refusal,
            _mint=_INGEST_MINT,
        )


def _coerce(value: Any) -> str:
    """Flatten a body's return value to text at the boundary.

    Deliberately not `repr` of a live object: the host must not end up holding
    something whose attributes it can read later, because those attributes
    would be tool-derived content that never passed through ingestion.
    """
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)
