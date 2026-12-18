"""Opening a checked path without re-opening the race the check closed.

`paths.resolve()` produces a symlink-free absolute path and the broker decides
against *that*. Between the decision and the syscall, any component of it can
be replaced with a symlink. `open("/root/a/b/c")` at that point follows the
new link and touches a file policy never saw. That gap is why Phase 1's
paths.py explicitly declined to claim TOCTOU safety and left
`ResolvedPath.tail_exists` as a flag for this module to consume.

## Two guarantees, and they need different mechanisms

**The path is still symlink-free.** `O_NOFOLLOW` only protects the *final*
component; swap an intermediate directory and it sails through. So we do not
open the path at all. We walk it: open `/`, then each directory component in
turn with `O_DIRECTORY | O_NOFOLLOW` relative to the previous one's fd, then
open the leaf relative to its parent's fd. Every component is asserted
non-symlink at the moment it is traversed, and because each open is relative
to a held fd, the directory that was checked is the directory that is used
even if the name is re-pointed underneath us. A swap anywhere gives ELOOP.

**The leaf is still what the check thought it was.** This is where
`tail_exists` earns its place, and it is not a detail:

    tail_exists=True   The check resolved an existing file. So open *without*
                       O_CREAT. If the leaf vanished between check and open,
                       we get ENOENT and refuse — we do not helpfully create
                       a file at a path whose existence was part of the
                       finding.

    tail_exists=False  The check resolved a path whose leaf did not exist,
                       and containment was judged against the deepest existing
                       ancestor. So open with O_CREAT | **O_EXCL**. If anything
                       is at that name now — a file, or an attacker's symlink
                       planted in the window — O_EXCL fails with EEXIST and we
                       refuse. Using plain O_CREAT here would silently accept
                       whatever appeared.

Getting this backwards is the interesting bug: O_EXCL on an existing file
refuses a legitimate overwrite, and plain O_CREAT on a non-existent one
accepts a planted file. The flag choice is a fact about what was checked, so
it is read off the grant rather than re-derived here. Re-statting to decide
would be exactly the race we are closing.

A note on `O_NOFOLLOW_ANY`, which macOS offers and which looks like it would
do the whole job in one syscall: it cannot be used here. It is rejected with
EINVAL when the path is relative to a dir fd, and every open in the walk is
relative to a dir fd by design. Choosing it would mean giving up the walk and
protecting only what a single absolute open protects — which on macOS also
means it fires on `/var/...` and `/tmp/...`, both symlinks, so it would refuse
ordinary paths. The walk stays; this note is here so nobody adds it back as a
belt-and-braces flag. (Verified, not assumed: it was in this file for one
commit and broke every read.)
"""

from __future__ import annotations

import errno
import os
from pathlib import Path

from jarvis.errors import Denied
from jarvis.paths import ResolvedPath

_CLOEXEC = getattr(os, "O_CLOEXEC", 0)

if os.open not in os.supports_dir_fd:  # pragma: no cover - platform guard
    raise ImportError(
        "jarvis executors require dir_fd support in os.open; without it the "
        "component-wise O_NOFOLLOW walk is impossible and the TOCTOU gap "
        "cannot be closed. Refusing to load rather than degrading silently."
    )


class UnsafePath(Denied):
    """The filesystem changed under a checked path. Always a refusal.

    A distinct type because this is not "you lack permission" — it is "the
    thing you were authorized to touch is not the thing that is there now",
    which is worth seeing separately in the audit log.
    """


def _walk_to_parent(path: Path) -> int:
    """Return an fd for `path.parent`, asserting no component is a symlink.

    The caller owns the fd and must close it.
    """
    parts = path.parts
    if len(parts) < 2 or parts[0] != os.sep:
        raise UnsafePath(f"{path} is not an absolute path", rule="io.not_absolute")

    fd = os.open(os.sep, os.O_RDONLY | os.O_DIRECTORY | _CLOEXEC)
    try:
        for component in parts[1:-1]:
            try:
                nxt = os.open(
                    component,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | _CLOEXEC,
                    dir_fd=fd,
                )
            except OSError as exc:
                # ELOOP and ENOTDIR are deliberately one case. With
                # O_DIRECTORY | O_NOFOLLOW a symlinked directory reports
                # ENOTDIR on macOS and ELOOP on Linux — the same swap, two
                # errnos, and POSIX permits both. Telling them apart would
                # need an lstat, which is another race for no benefit: either
                # way the component is not the directory that was checked, and
                # either way we refuse. (Found by test, not by reading the
                # man page; the first version of this reported "no longer a
                # directory" for what was actually a symlink.)
                if exc.errno in (errno.ELOOP, errno.EMLINK, errno.ENOTDIR):
                    raise UnsafePath(
                        f"{path}: component {component!r} is a symlink or is no "
                        f"longer a directory; it was a real directory when policy "
                        f"resolved this path. Refusing.",
                        rule="io.component_swap",
                    ) from None
                raise UnsafePath(
                    f"{path}: cannot traverse {component!r} ({exc.strerror})",
                    rule="io.traverse_failed",
                ) from None
            os.close(fd)
            fd = nxt
        return fd
    except BaseException:
        os.close(fd)
        raise


def open_for_read(resolved: ResolvedPath) -> int:
    """Open the checked path read-only. Returns an fd the caller must close."""
    path = resolved.resolved
    if not resolved.tail_exists:
        raise UnsafePath(
            f"{path} did not exist when policy checked it; a read of a path "
            f"that has appeared since is a different call and needs a new grant",
            rule="io.appeared",
        )
    parent = _walk_to_parent(path)
    try:
        return _open_leaf(parent, path, os.O_RDONLY)
    finally:
        os.close(parent)


def open_for_write(resolved: ResolvedPath) -> int:
    """Open the checked path for writing, with flags chosen by `tail_exists`.

    See the module docstring. This is the only place that decision is made.
    """
    path = resolved.resolved
    if resolved.tail_exists:
        # It existed at check time. Do NOT pass O_CREAT: if it is gone now,
        # the finding no longer describes reality and we refuse rather than
        # create.
        flags = os.O_WRONLY | os.O_TRUNC
    else:
        # It did not exist at check time. O_EXCL turns "something is here now"
        # into a hard failure instead of a silent overwrite of whatever was
        # planted in the window.
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL

    parent = _walk_to_parent(path)
    try:
        return _open_leaf(parent, path, flags, mode=0o600)
    finally:
        os.close(parent)


def _open_leaf(parent_fd: int, path: Path, flags: int, mode: int = 0o600) -> int:
    leaf = path.name
    try:
        return os.open(
            leaf,
            flags | os.O_NOFOLLOW | _CLOEXEC,
            mode,
            dir_fd=parent_fd,
        )
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.EMLINK):
            raise UnsafePath(
                f"{path} is a symlink at open time; policy resolved a real file. "
                f"Refusing rather than following it.",
                rule="io.symlink_swap",
            ) from None
        if exc.errno == errno.EEXIST:
            raise UnsafePath(
                f"{path} did not exist when policy checked it but exists now; "
                f"refusing to overwrite something that appeared in the window",
                rule="io.raced_create",
            ) from None
        if exc.errno == errno.ENOENT:
            raise UnsafePath(
                f"{path} existed when policy checked it and is gone now; "
                f"refusing to recreate it",
                rule="io.vanished",
            ) from None
        raise UnsafePath(
            f"{path}: cannot open ({exc.strerror})", rule="io.open_failed"
        ) from None


def read_text(resolved: ResolvedPath, *, max_bytes: int) -> str:
    """Read the checked path, capped. Decoding is lossy on purpose.

    A tool result is context, not a file round-trip; raising UnicodeDecodeError
    on a stray byte would turn "the file has one bad byte" into a tool failure.
    """
    fd = open_for_read(resolved)
    try:
        chunks: list[bytes] = []
        remaining = max_bytes + 1
        while remaining > 0:
            chunk = os.read(fd, min(65536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
    finally:
        os.close(fd)

    raw = b"".join(chunks)
    truncated = len(raw) > max_bytes
    text = raw[:max_bytes].decode("utf-8", errors="replace")
    if truncated:
        text += f"\n…[truncated at {max_bytes} bytes]"
    return text


def write_text(resolved: ResolvedPath, content: str) -> int:
    """Write the checked path. Returns bytes written."""
    payload = content.encode()
    fd = open_for_write(resolved)
    try:
        written = 0
        while written < len(payload):
            written += os.write(fd, payload[written:])
        os.fsync(fd)
        return written
    finally:
        os.close(fd)


def list_dir(facts: "ResolvedPath", *, limit: int = 500) -> str:
    """Directory entries, read through a dir fd opened with O_NOFOLLOW.

    Same reasoning as `read_text`: the broker checked a resolved path, and
    between that check and this call the final component could be swapped for
    a symlink pointing somewhere else. Opening with O_NOFOLLOW and listing the
    descriptor — rather than the path string — means a swap makes this fail
    instead of quietly listing a directory nobody authorized.
    """
    import os

    try:
        fd = os.open(facts.resolved, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY)
    except NotADirectoryError:
        raise IsADirectoryError(f"{facts.resolved} is not a directory") from None
    except OSError as exc:
        raise OSError(f"cannot list {facts.resolved}: {exc.strerror}") from None
    try:
        names = []
        with os.scandir(fd) as entries:
            for entry in entries:
                if len(names) >= limit:
                    names.append(f"… truncated at {limit} entries")
                    break
                try:
                    kind = "dir" if entry.is_dir(follow_symlinks=False) else "file"
                    if entry.is_symlink():
                        kind = "symlink"
                except OSError:
                    kind = "?"
                names.append(f"{kind:7} {entry.name}")
    finally:
        os.close(fd)
    return "\n".join(sorted(names)) or "(empty directory)"


def stat_path(facts: "ResolvedPath") -> str:
    """Type, size and mtime. Does not follow a final symlink."""
    import os
    import time

    try:
        info = os.lstat(facts.resolved)
    except OSError as exc:
        raise OSError(f"cannot stat {facts.resolved}: {exc.strerror}") from None
    import stat as stat_module

    if stat_module.S_ISDIR(info.st_mode):
        kind = "directory"
    elif stat_module.S_ISLNK(info.st_mode):
        kind = "symlink"
    elif stat_module.S_ISREG(info.st_mode):
        kind = "file"
    else:
        kind = "special"
    when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(info.st_mtime))
    return (f"{facts.resolved}\n  type: {kind}\n  size: {info.st_size} bytes\n"
            f"  modified: {when}\n  mode: {oct(info.st_mode)[-4:]}")
