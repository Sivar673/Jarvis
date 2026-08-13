"""Measuring the single-writer audit lock, because Phase 3 guessed.

The Phase 3 README predicted:

    **The audit chain's single writer becomes a bottleneck, not a race.** Every
    memory write presumably wants an audit record, and they all serialize
    through one lock in one process. The 26µs round trip is fine at four calls
    a turn; it is not obviously fine at memory-write rates. This one is a
    performance prediction and I have not measured it.

So: measure it, and do not optimize first. `AuditLog.write` is deliberately
untouched by Phase 4 — the obvious change is to cache the last hash instead of
re-reading the file, and making that change before knowing whether it matters
is how a correctness property gets traded for a number nobody needed.

Run:  python -m jarvis.bench_audit
"""

from __future__ import annotations

import statistics
import tempfile
import threading
import time
from pathlib import Path

from jarvis.audit import AuditLog
from jarvis.chain import ProvenanceChain
from jarvis.provenance import Channel, TurnContext


def _percentiles(samples: list[float]) -> dict[str, float]:
    ordered = sorted(samples)
    def at(fraction: float) -> float:
        return ordered[min(len(ordered) - 1, int(len(ordered) * fraction))] * 1e6
    return {"n": len(samples), "mean_us": statistics.fmean(ordered) * 1e6,
            "p50_us": at(0.50), "p95_us": at(0.95), "p99_us": at(0.99),
            "max_us": ordered[-1] * 1e6}


def write_cost(count: int = 2000) -> dict[str, float]:
    """One writer, growing file. This is the shape that matters.

    `_last_hash` reads the whole log to find its final line, so the cost of a
    write is a function of how many writes came before it. At four records a
    turn nobody notices. A memory tier writes an `ingest` per tool result, a
    `memory_write` per record and a `recall` per tainted read, and the file is
    append-only forever.
    """
    with tempfile.TemporaryDirectory() as directory:
        audit = AuditLog(Path(directory) / "audit.jsonl")
        samples = []
        for index in range(count):
            start = time.perf_counter()
            audit.write("bench", index=index, tool="fs.read",
                        args={"path": "/some/reasonable/length/of/path.md"})
            samples.append(time.perf_counter() - start)
        stats = _percentiles(samples)
        stats["file_kb"] = audit.path.stat().st_size / 1024
        # The point of the growing-file shape: compare the first hundred
        # writes against the last hundred.
        stats["first_100_us"] = statistics.fmean(samples[:100]) * 1e6
        stats["last_100_us"] = statistics.fmean(samples[-100:]) * 1e6
        return stats


def contended_cost(threads: int = 8, per_thread: int = 250) -> dict[str, float]:
    """Every writer through one lock, which is the single-writer guarantee.

    Serializing is not an implementation detail to be optimized away: it is
    what makes the read-then-append race impossible, and Phase 2 measured that
    race breaking the chain at line 4 of 80.
    """
    with tempfile.TemporaryDirectory() as directory:
        audit = AuditLog(Path(directory) / "audit.jsonl")
        lock = threading.Lock()
        samples: list[float] = []
        samples_lock = threading.Lock()

        def worker(worker_id: int) -> None:
            local = []
            for index in range(per_thread):
                start = time.perf_counter()
                with lock:
                    audit.write("bench", worker=worker_id, index=index)
                local.append(time.perf_counter() - start)
            with samples_lock:
                samples.extend(local)

        started = time.perf_counter()
        workers = [threading.Thread(target=worker, args=(i,)) for i in range(threads)]
        for thread in workers:
            thread.start()
        for thread in workers:
            thread.join()
        wall = time.perf_counter() - started

        stats = _percentiles(samples)
        stats["threads"] = threads
        stats["wall_s"] = wall
        stats["writes_per_second"] = len(samples) / wall
        ok, _, _ = audit.verify()
        stats["chain_intact"] = 1.0 if ok else 0.0
        return stats


def memory_turn_cost(records: int = 40) -> dict[str, float]:
    """What one realistic memory-heavy turn costs in audit writes.

    A turn that reads four tools, writes three durable records and recalls ten
    tainted ones. Counted rather than assumed, because "every memory write
    presumably wants an audit record" was the load-bearing word in the
    prediction.
    """
    with tempfile.TemporaryDirectory() as directory:
        audit = AuditLog(Path(directory) / "audit.jsonl")
        chain = ProvenanceChain(audit)
        # Pre-age the log so the measurement is not of an empty file.
        for index in range(2000):
            audit.write("prior", index=index)

        before = audit.path.stat().st_size
        start = time.perf_counter()
        for _ in range(records):
            turn = TurnContext(user_present=True, recorder=chain.recorder)
            for tool in range(4):
                turn.ingest(Channel.TOOL_RESULT, f"fs.read:{tool}", "x" * 400)
            for record in range(3):
                chain.anchor("memory_write", turn, record_id=f"mem-{record}",
                             content_digest="d" * 16, key="k", tier="durable")
            for _ in range(10):
                provenance = chain.resolve("0" * 64)
                chain.readmit(turn, provenance, locator="memory:k", digest="d")
        elapsed = time.perf_counter() - start

        return {"turns": records, "seconds": elapsed,
                "ms_per_turn": elapsed / records * 1000,
                "log_growth_kb": (audit.path.stat().st_size - before) / 1024,
                "kb_per_turn": (audit.path.stat().st_size - before) / 1024 / records}


def resolve_cost(entries: int = 5000, lookups: int = 2000) -> dict[str, float]:
    """The read side. `ChainIndex` tails the file rather than re-reading it,
    so a lookup should not care how long the log is."""
    with tempfile.TemporaryDirectory() as directory:
        audit = AuditLog(Path(directory) / "audit.jsonl")
        chain = ProvenanceChain(audit)
        turn = TurnContext(user_present=True, recorder=chain.recorder)
        hashes = [chain.anchor("memory_write", turn, record_id=f"mem-{i}",
                               content_digest="d" * 16)
                  for i in range(entries)]

        samples = []
        for index in range(lookups):
            target = hashes[index % len(hashes)]
            start = time.perf_counter()
            chain.resolve(target, expect_event="memory_write")
            samples.append(time.perf_counter() - start)
        stats = _percentiles(samples)
        stats["index_refreshes"] = float(chain.index.refreshes)
        stats["indexed_entries"] = float(len(chain.index))
        return stats


def aged_log_cost(sizes_mb: tuple[int, ...] = (1, 4, 16, 48)) -> list[dict[str, float]]:
    """Write cost against a log that has been in use for a while.

    This is the measurement the prediction actually needed. `_last_hash` opens
    the file and iterates to the final line on **every** write, so the cost of
    appending record N is a function of N. Growing-file above showed the slope
    over 2000 records; this shows where it ends up after a month.
    """
    out = []
    for megabytes in sizes_mb:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "audit.jsonl"
            audit = AuditLog(path)
            # Build the bulk cheaply: the chain is not being verified here,
            # only the cost of finding the last line of a large file.
            filler = ('{"event":"filler","prev":"' + "0" * 64
                      + '","hash":"' + "0" * 64 + '","pad":"' + "x" * 300 + '"}\n')
            with path.open("a") as handle:
                for _ in range(int(megabytes * 1024 * 1024 / len(filler))):
                    handle.write(filler)

            samples = []
            for index in range(200):
                start = time.perf_counter()
                audit.write("bench", index=index)
                samples.append(time.perf_counter() - start)
            stats = _percentiles(samples)
            stats["log_mb"] = path.stat().st_size / 1024 / 1024
            out.append(stats)
    return out


def fsync_attribution(count: int = 500) -> dict[str, float]:
    """How much of a write is the durability call rather than the lock.

    Matters because the two have different fixes and only one of them is a
    trade. Caching the last hash is free correctness-wise; dropping `fsync`
    buys latency by making the log lossy on power failure, which is a
    different conversation.
    """
    import os

    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "raw.jsonl"
        line = b'{"event":"bench","pad":"' + b"x" * 200 + b'"}\n'

        with_sync, without_sync = [], []
        for sync in (True, False):
            samples = with_sync if sync else without_sync
            for _ in range(count):
                start = time.perf_counter()
                fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
                try:
                    os.write(fd, line)
                    if sync:
                        os.fsync(fd)
                finally:
                    os.close(fd)
                samples.append(time.perf_counter() - start)

        return {"with_fsync_us": statistics.fmean(with_sync) * 1e6,
                "without_fsync_us": statistics.fmean(without_sync) * 1e6,
                "fsync_share": (statistics.fmean(with_sync)
                                - statistics.fmean(without_sync))
                / statistics.fmean(with_sync)}


def main() -> None:
    print("audit write, one writer, growing file")
    for key, value in write_cost().items():
        print(f"  {key:20} {value:10.2f}")

    print("\naudit write, 8 threads through the single lock")
    for key, value in contended_cost().items():
        print(f"  {key:20} {value:10.2f}")

    print("\none memory-heavy turn (4 ingests, 3 writes, 10 recalls)")
    for key, value in memory_turn_cost().items():
        print(f"  {key:20} {value:10.2f}")

    print("\nprovenance resolution against a 5000-entry log")
    for key, value in resolve_cost().items():
        print(f"  {key:20} {value:10.2f}")

    print("\nwrite cost against an aged log")
    for row in aged_log_cost():
        print(f"  {row['log_mb']:6.1f} MB   mean {row['mean_us']:9.1f}us   "
              f"p50 {row['p50_us']:9.1f}us   p99 {row['p99_us']:9.1f}us")

    print("\nwhere a write's time goes")
    for key, value in fsync_attribution().items():
        print(f"  {key:20} {value:10.3f}")


if __name__ == "__main__":
    main()
