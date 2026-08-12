"""One rule about arguments, stated once and enforced at the broker.

    **No argument may resolve after the approval prompt is built.**

An approval is bound to `digest_args`. That binding is the reason approving
"send mail to alice" cannot be replayed to send mail to mallory — and it is
worth exactly as much as the claim that the arguments in the prompt are the
arguments the executor acts on. Anything that turns into a different value
between the prompt and the syscall voids it, silently, while every check in
the system continues to report success.

Two instances, one of them already here:

    memory      "send it to the usual address". If the recipient is looked up
                after the prompt was rendered, the user approved a phrase and
                the executor sent an email.

    globs       `rm src/*.py` approved as a string, expanded at execute time
                against whatever the directory holds by then. Phase 6, but the
                rule cannot be written twice and mean the same thing.

The rule is enforced in three parts, because "resolves late" has three shapes:

**1. An argument must be a value, not a promise.** `freeze` accepts strings,
numbers, booleans, None, paths, and lists and dicts of those. Everything else
— any object, any callable, any lazily-evaluated thing — is refused with
`resolution.late`. This is a widening of what the old `digest_args` did: it
passed unknown types to `json.dumps(default=repr)`, so an object whose repr is
stable but whose contents are not digested identically before and after it
changed. A silent fallback in the middle of an integrity check is the wrong
kind of forgiving.

**2. A deferred value says so in the type system.** `Deferred` exists for the
component that *has* an unresolved reference and would otherwise be tempted to
pass it as a plain string. It is not a feature — it is a shape that the broker
refuses loudly, so a substitution the host has not performed yet fails at the
authorization it would have corrupted rather than at the executor.

**3. Anything that expands is expanded before the prompt.** Declared in
`ToolRequest.glob_args`, expanded by the broker, and the *expansion* is what
enters `resolved_args`, the digest, and the prompt. The executor reads
`Grant.expansion(name)`, which raises for an argument nobody declared — the
same trick `Grant.facts()` uses for paths, and for the same reason: guessing
would guess the unsafe way.

What none of this can catch is a host that resolves late and passes the result
as an ordinary string. That case fails *closed* rather than open — the digest
differs from the one in the prompt, the in-turn approval does not match, and
the user is asked again — which is annoying and safe, and is asserted in the
tests so that the difference between the two failure directions stays visible.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from jarvis.errors import Denied

MAX_DEPTH = 8
"""Structures deeper than this are refused rather than walked.

Not a security limit — a recursion guard. Arguments are a flat mapping in
every tool that exists; anything eight levels deep is a serialized object,
which is case 1."""


@dataclass(frozen=True)
class Deferred:
    """A reference to a value that is not known yet.

    Exists so that "I have not resolved this" is expressible. Every code path
    that meets one refuses it; there is no branch anywhere that resolves one,
    on purpose. The component holding the reference is the component that
    knows how to resolve it, and it must do so before it asks for permission.
    """

    kind: str
    """What would resolve it: "memory", "glob", "selection"."""

    reference: str
    """The unresolved form, for the error message."""

    def __str__(self) -> str:  # pragma: no cover - only reached in messages
        return f"<unresolved {self.kind}: {self.reference}>"


class LateResolution(Denied):
    """An argument that would have resolved after the prompt was built.

    A subclass of `Denied` so every existing caller — the service's verdict
    encoder, the ingest chokepoint, the executors — handles it as the refusal
    it is, without a new branch each. The rule string is always
    `resolution.late`.
    """

    def __init__(self, message: str):
        super().__init__(message, rule="resolution.late")


_VALUE_TYPES = (str, int, float, bool, type(None))


def freeze(args: dict[str, Any]) -> dict[str, Any]:
    """Return the arguments as pure values, or raise `LateResolution`.

    The returned structure is what the prompt shows, what the digest covers,
    and what the executor receives. Those being the same object is the whole
    guarantee, so this returns a copy rather than the caller's dict: a caller
    that mutates its own argument dict after authorizing must not thereby
    change what was approved.
    """
    if not isinstance(args, dict):
        raise LateResolution(
            f"arguments must be a mapping of names to values, got {type(args).__name__}"
        )
    return {str(name): _freeze_value(name, value, depth=0) for name, value in args.items()}


def _freeze_value(name: str, value: Any, *, depth: int) -> Any:
    if depth > MAX_DEPTH:
        raise LateResolution(
            f"argument {name!r} nests more than {MAX_DEPTH} levels deep; "
            f"an argument is a value, not a serialized object"
        )
    if isinstance(value, Deferred):
        raise LateResolution(
            f"argument {name!r} is an unresolved {value.kind} reference "
            f"({value.reference!r}). It has to be resolved before authorization, "
            f"because the approval prompt is built from these arguments and an "
            f"argument that resolves afterwards is not the one the user approved."
        )
    if isinstance(value, bool) or isinstance(value, _VALUE_TYPES):
        return value
    if isinstance(value, Path):
        # A path is a value with a str spelling. Accepted and flattened, so the
        # digest does not depend on whether the caller passed `Path` or `str`.
        return str(value)
    if isinstance(value, (list, tuple)):
        return [_freeze_value(f"{name}[{i}]", item, depth=depth + 1)
                for i, item in enumerate(value)]
    if isinstance(value, dict):
        return {str(key): _freeze_value(f"{name}.{key}", item, depth=depth + 1)
                for key, item in value.items()}
    raise LateResolution(
        f"argument {name!r} is a {type(value).__name__}, which is not a value. "
        f"Only strings, numbers, booleans, null, paths and lists or mappings of "
        f"those may be authorized: anything else can hold a different value by "
        f"the time the executor reads it, and the approval would not cover it."
    )


def digest(frozen: dict[str, Any]) -> str:
    """Stable digest of already-frozen arguments.

    No `default=` fallback. `freeze` has already established that everything
    here is serializable, so a `TypeError` from here would mean the two
    functions disagree, and that is a crash worth having rather than a repr
    quietly standing in for a value.
    """
    return hashlib.sha256(
        json.dumps(frozen, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def digest_args(args: dict[str, Any]) -> str:
    """Freeze and digest in one step. The common case.

    An approval is bound to this value, so approving "send mail to alice"
    cannot be replayed to send mail to mallory.
    """
    return digest(freeze(args))
