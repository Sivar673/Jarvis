"""Path resolution for containment checks.

Every filesystem argument is resolved here exactly once, and the *resolved*
value is what gets policy-checked, audited, and handed to the executor. The
caller's original string is never used to open anything. That single rule
kills a whole class of bugs where policy inspects one path and the syscall
touches another.

Threats handled here:

  ``..`` traversal        resolve() collapses it before containment is tested.
  symlink escape          resolve() follows every component, so a link inside
                          a root that points outside lands outside and fails
                          containment.
  case tricks             on a case-insensitive filesystem ``/USERS/x`` and
                          ``/Users/x`` are the same file; comparisons fold case
                          when the filesystem does. Deny matching *always*
                          folds, so a deny rule cannot be dodged by casing.
  non-existent tails      writes target paths that do not exist yet. resolve()
                          is non-strict: it resolves the existing prefix and
                          appends the remainder, then we separately verify the
                          deepest existing ancestor is contained.

Not handled here, by design: TOCTOU on the unresolved tail. Between this
check and the syscall a component could be replaced with a symlink. The
executor closes that gap with O_NOFOLLOW / dir-fd relative opens; this module
flags the exposure via ``ResolvedPath.tail_exists`` so the executor knows when
it matters.
"""

from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass
from pathlib import Path, PurePath


@dataclass(frozen=True)
class ResolvedPath:
    original: str
    resolved: Path
    tail_exists: bool
    """False when the final component did not exist at resolution time."""

    def __str__(self) -> str:
        return str(self.resolved)


def _filesystem_folds_case() -> bool:
    """Probe the real filesystem rather than guessing from sys.platform.

    A case-sensitive volume can be mounted on macOS and a case-insensitive one
    on Linux, so the platform name is not evidence.
    """
    try:
        with tempfile.NamedTemporaryFile(prefix="Jarvis_CaseProbe_") as handle:
            return os.path.exists(handle.name.upper()) and os.path.exists(
                handle.name.lower()
            )
    except OSError:
        return True  # fail toward the more permissive *matcher*, i.e. stricter deny


_FOLDS_CASE = _filesystem_folds_case()


def fold(value: str | PurePath) -> str:
    """Normalize for containment comparison, honouring filesystem semantics."""
    text = str(value)
    return text.casefold() if _FOLDS_CASE else text


def fold_always(value: str | PurePath) -> str:
    """Normalize for *deny* comparison. Always folds.

    Deny rules fold unconditionally: on a case-sensitive volume this can match
    a file the rule did not literally name (``.SSH`` vs ``.ssh``), which is an
    acceptable false positive for a rule whose entire job is to say no.
    """
    return str(value).casefold()


def resolve(raw: str | os.PathLike[str], *, base: Path | None = None) -> ResolvedPath:
    """Resolve ``raw`` to an absolute, symlink-free path.

    ``base`` anchors relative paths. It defaults to the process cwd, but
    callers in the broker always pass an explicit base so that a tool's notion
    of "current directory" can never silently relocate a check.
    """
    candidate = Path(raw).expanduser()
    if not candidate.is_absolute():
        candidate = (base or Path.cwd()) / candidate

    tail_exists = candidate.exists() or candidate.is_symlink()
    resolved = candidate.resolve()
    return ResolvedPath(original=str(raw), resolved=resolved, tail_exists=tail_exists)


def deepest_existing(path: Path) -> Path:
    """The nearest ancestor of ``path`` that exists on disk.

    For a write to ``roots/a/b/new.txt`` where ``b`` is absent, containment
    must still be judged against something real; this returns it.
    """
    current = path
    while not current.exists():
        parent = current.parent
        if parent == current:
            return current
        current = parent
    return current


def is_contained(child: Path, root: Path) -> bool:
    """True when ``child`` is ``root`` or lies beneath it.

    Both sides are assumed already resolved. Comparison is component-wise, so
    ``/Users/rithish/Jarvis-evil`` is correctly *not* contained by
    ``/Users/rithish/Jarvis`` — a plain string prefix test gets this wrong.
    """
    child_parts = [fold(p) for p in child.parts]
    root_parts = [fold(p) for p in root.parts]
    return child_parts[: len(root_parts)] == root_parts


def contained_by_any(child: Path, roots: list[Path]) -> Path | None:
    """Return the first root containing ``child``, or None."""
    for root in roots:
        if is_contained(child, root):
            return root
    return None
