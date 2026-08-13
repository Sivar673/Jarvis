"""Paths that define enforcement, and therefore cannot be edited by tools.

Phase 1 had a hole. `~/Jarvis` is a declared root, and `policy.toml`,
`audit.jsonl` and the `jarvis` package itself all live inside it. A
confirm-tier `fs.write` — one standing grant away from silent — could rewrite
the tier table, blank the deny list, or change `Tier.__lt__` so that NEVER
sorts below AUTO. Every check downstream would then pass, correctly, against
a policy the user never wrote.

So these paths are removed from the tool surface entirely, *before* and
independent of any root-membership test. Being inside a declared root is not
a licence to edit the thing that decides what the roots are.

Two design choices worth stating plainly:

**Reads are still allowed.** The protection is against mutation, not
disclosure. `policy.toml` and the source are in git and world-readable on
disk; pretending they are secret would buy nothing real while making the
assistant unable to answer "what am I allowed to do?". Enforcement holds
because the checks run, not because the assistant cannot read them.

**The read allowlist is closed, not open.** A protected path is refused for
every tool except the three named below. Keying only on `ToolRequest.writes`
would make protection depend on a caller correctly declaring itself a mutator
— a new `fs.chmod` that forgot the flag would sail through. Unknown tool,
unknown intent, refused.

**Phase 4 adds a second, stricter category.** The memory store is not merely
protected, it is *secret*: no tool may touch it at all, read included. The
"reads are still allowed" argument above turns entirely on `policy.toml` and
the source being in git and world-readable, so treating them as secret would
buy nothing real. None of that is true of the memory store. It is not in git,
it is 0600, and it holds whatever the user asked the assistant to remember.

There is a second reason, and it is the structural one. Memory content is
supposed to arrive through `memory.recall`, which resolves each record's
provenance and readmits it into the turn. `fs.read` on the store file would
hand the same bytes over with none of that — the turn would be tainted as a
file read, which is safe, but the per-record chain would be bypassed and the
store's whole point along with it. A retrieval path that returns content
without its audit reference is exactly what memory.py is built to make
impossible; leaving `fs.read` as an alternate route would make that a
convention rather than a property.

What this does NOT cover, and it is the significant gap: `shell.run` takes no
`path_args`, so `sh -c 'echo ... > policy.toml'` never reaches this check.
Shell is confirm-tier, so it costs an approval — but a standing grant on
`shell.run` re-opens the hole completely. `cat memory.jsonl` is the same hole
pointed at the secret category. See README, residual gaps.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from jarvis.config import PolicyConfig

READ_ONLY_TOOLS: frozenset[str] = frozenset({"fs.read", "fs.list", "fs.stat"})
"""The only tools permitted to touch a protected path at all.

Closed by construction: anything not named here is refused, including tools
that do not exist yet. Extending this set is a source edit — which is itself
a protected path, so it takes a human at a keyboard.
"""


def package_dir() -> Path:
    """The directory holding the enforcement code, resolved.

    Derived from this module's own location rather than from config, so it is
    correct for an editable checkout, a wheel in a venv, or a zipapp, and
    cannot be pointed elsewhere by editing policy.
    """
    return Path(__file__).resolve().parent


def protected_paths(config: "PolicyConfig") -> tuple[Path, ...]:
    """Every path whose contents determine what the layer permits or records.

    Ordered from most to least obvious:

      the jarvis package   broker.py decides; tiers.py orders; paths.py
                           resolves; config.py parses. Protecting only
                           `broker.py` would be theatre — `tiers.py` is a
                           three-line file that inverts the whole tier lattice.
      policy.toml          the ground truth for roots, tiers and deny rules.
      audit.jsonl          not enforcement, but the record of it. A tool that
                           can rewrite the log can erase what it did.
      queue.jsonl          background drafts awaiting promotion. Writable
                           means forgeable: append an item, wait for the user
                           to promote it in a foreground turn.
      HALTED               the kill-switch sentinel.
      memory.jsonl         writable state that steers future behaviour, which
                           is closer to policy than to data. Also secret —
                           see `secret_paths`, which is the check that
                           actually fires for it.
    """
    candidates = [
        package_dir(),
        config.policy_path,
        config.audit_path,
        config.queue_path,
        config.killswitch_path,
        getattr(config, "memory_path", None),
    ]
    seen: dict[str, Path] = {}
    for candidate in candidates:
        if candidate is None:
            continue
        resolved = Path(candidate).expanduser().resolve()
        seen.setdefault(str(resolved), resolved)
    return tuple(seen.values())


def secret_paths(config: "PolicyConfig") -> tuple[Path, ...]:
    """Paths no tool may touch at all, reads included.

    Currently one: the durable memory store. The bar for adding to this list
    is higher than for `protected_paths` — a path belongs here only when
    *disclosure* through a tool is itself the harm, and when there is a
    non-tool route to the same content for the legitimate case. Memory
    qualifies on both: it holds user content that is nowhere else, and
    `memory.recall` exists precisely so the assistant can reach it with
    provenance attached.
    """
    candidate = getattr(config, "memory_path", None)
    if candidate is None:
        return ()
    return (Path(candidate).expanduser().resolve(),)


def violation(path: Path, *, tool: str | None, config: "PolicyConfig") -> str | None:
    """Return a refusal reason if ``tool`` may not touch ``path``, else None.

    ``path`` must already be resolved. ``tool`` of None means the caller could
    not name one, which is treated as unknown and refused — the CLI passes a
    real tool name so that `jarvis check fs.read policy.toml` still answers.

    Secrets are checked before the read allowlist, because the allowlist is
    what they are an exception to.
    """
    from jarvis.paths import is_contained

    for secret in secret_paths(config):
        if is_contained(path, secret):
            return (
                f"{path} is the assistant's memory store; no tool may read or "
                f"write it, including {tool or 'unknown tool'}. Recall goes "
                f"through memory.recall, which attaches each record's "
                f"provenance; a file read would not."
            )

    if tool in READ_ONLY_TOOLS:
        return None
    for protected in protected_paths(config):
        if is_contained(path, protected):
            return (
                f"{path} defines or records enforcement (protected: {protected}); "
                f"{tool or 'unknown tool'} may not modify it. Edit it yourself."
            )
    return None
