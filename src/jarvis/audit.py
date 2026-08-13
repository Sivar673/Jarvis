"""Append-only audit log.

One JSON object per line so the file stays greppable:

    grep '"decision":"denied"' audit.jsonl | jq -r '.tool + " " + .reason'
    grep '"origin":"background"' audit.jsonl
    grep '"tainted":true' audit.jsonl

Append-only is enforced three ways, in increasing order of strength:

  1. The writer only ever opens with O_APPEND, so concurrent servers cannot
     interleave partial lines and no seek can overwrite history.
  2. Each record carries the hash of the previous one. Deleting or editing a
     line breaks the chain, and `jarvis audit --verify` reports the first
     broken index. This makes tampering detectable, not impossible.
  3. The file is chmod 0600 on creation, and the operator is expected to set
     the append-only file flag (`chflags uappnd` on macOS, `chattr +a` on
     Linux) outside the process. Code running as the user can always undo
     that, which is exactly why the hash chain exists as well.

Records are written *before* execution for the request and again after for
the result. A crash mid-command therefore leaves the intent on disk, which is
the property you want when reconstructing what happened.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any

GENESIS = "0" * 64

_REDACT_KEYS = {"password", "token", "secret", "api_key", "authorization", "cookie"}
_MAX_VALUE_LEN = 512


def canonical(record: dict[str, Any]) -> str:
    """The exact bytes a record's hash is taken over.

    One function, three callers: the writer, `verify`, and the chain resolver
    in chain.py. Phase 4 made a record's hash load-bearing at *lookup* time —
    a memory record names an audit entry, and resolving it recomputes that
    entry's hash — so a second, subtly different canonicalization would not
    show up as a failing verify, it would show up as memory that cannot be
    recalled. The three uses share this function so they cannot drift.
    """
    return json.dumps(record, sort_keys=True, default=str, separators=(",", ":"))


def record_hash(record: dict[str, Any]) -> str:
    """Hash of a record body. `hash` itself is never part of its own preimage."""
    body = {k: v for k, v in record.items() if k != "hash"}
    return hashlib.sha256(canonical(body).encode()).hexdigest()


def _redact(args: dict[str, Any]) -> dict[str, Any]:
    """Keep the log useful without turning it into a second credential store."""
    out: dict[str, Any] = {}
    for key, value in args.items():
        if key.casefold() in _REDACT_KEYS:
            out[key] = "<redacted>"
            continue
        text = value if isinstance(value, (int, float, bool, type(None))) else str(value)
        if isinstance(text, str) and len(text) > _MAX_VALUE_LEN:
            text = text[:_MAX_VALUE_LEN] + f"…<+{len(text) - _MAX_VALUE_LEN}B>"
        out[key] = text
    return out


class AuditLog:
    def __init__(self, path: Path):
        self.path = path
        self._cached_hash: str | None = None
        self._cached_size: int | None = None
        """The last hash this instance wrote, and the file size it left
        behind. Both, because the size is what makes the cache safe: see
        `_last_hash`."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            # 0600 from the moment it exists; never widen it later.
            fd = os.open(self.path, os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
            os.close(fd)

    def _last_hash(self) -> str:
        """The hash to chain from, cached against the file's size.

        This used to read the whole log on every write, which made appending
        record N cost O(N) and the log as a whole cost O(N²). Phase 3
        predicted it would matter at memory-write rates and did not measure
        it; Phase 4 measured it, and the answer was **440µs per megabyte of
        log, on every single write** — 21ms per write against a 48MB log,
        with a memory-heavy turn issuing around 57 of them. See
        `bench_audit.py` and the README.

        The cache is guarded by the file's size rather than trusted. If
        anything else has appended — a second process, a human with an editor
        — the size will not be what this instance last left, and the full scan
        runs. So the fast path is an `fstat`, and correctness does not depend
        on this being the only writer. It costs one `stat` per write to keep a
        property the architecture already claims but should not have to.
        """
        try:
            size = self.path.stat().st_size
        except FileNotFoundError:
            return GENESIS
        if self._cached_hash is not None and self._cached_size == size:
            return self._cached_hash

        last = None
        try:
            with self.path.open("rb") as handle:
                for line in handle:
                    if line.strip():
                        last = line
        except FileNotFoundError:
            return GENESIS
        if last is None:
            value = GENESIS
        else:
            try:
                value = json.loads(last)["hash"]
            except (json.JSONDecodeError, KeyError):
                value = GENESIS
        self._cached_hash, self._cached_size = value, size
        return value

    def write(self, event: str, **fields: Any) -> dict[str, Any]:
        """Append one record and return it. Never raises on serialization."""
        if "args" in fields and isinstance(fields["args"], dict):
            fields["args"] = _redact(fields["args"])

        record: dict[str, Any] = {
            "ts": time.time(),
            "iso": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime()),
            "event": event,
            **fields,
        }
        record["prev"] = self._last_hash()
        record["hash"] = record_hash(record)

        line = canonical(record) + "\n"
        fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, line.encode())
            os.fsync(fd)
            # Taken from the descriptor we just wrote through, so the size
            # recorded is the size this write produced even if another writer
            # appends immediately afterwards — in which case the next call
            # sees a mismatch and rescans, which is the intended behaviour.
            self._cached_size = os.fstat(fd).st_size
            self._cached_hash = record["hash"]
        finally:
            os.close(fd)
        return record

    def verify(self) -> tuple[bool, int | None, str]:
        """Walk the chain. Returns (ok, first_bad_line_number, message)."""
        prev = GENESIS
        index = 0
        with self.path.open("rb") as handle:
            for index, raw in enumerate(handle, start=1):
                if not raw.strip():
                    continue
                try:
                    record = json.loads(raw)
                except json.JSONDecodeError:
                    return False, index, "line is not valid JSON"
                if record.get("prev") != prev:
                    return False, index, (
                        f"prev mismatch: record claims {record.get('prev', '')[:12]}, "
                        f"chain expects {prev[:12]} — a preceding line was altered or removed"
                    )
                stated = record.get("hash")
                if stated != record_hash(record):
                    return False, index, "record body does not match its own hash"
                prev = stated
        return True, None, f"chain intact across {index} record(s)"

    def tail(self, count: int = 20) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        with self.path.open("rb") as handle:
            lines = [ln for ln in handle if ln.strip()]
        out = []
        for raw in lines[-count:]:
            try:
                out.append(json.loads(raw))
            except json.JSONDecodeError:
                continue
        return out
