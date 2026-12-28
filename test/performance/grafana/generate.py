"""Standalone, deterministic Grafana synthetic data in VictoriaMetrics JSON Lines."""

import argparse
import json
import random
import re
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from functools import partial
from urllib.request import urlopen

from workload import LEVELS, groups, step_metrics

METRICS = (
    "step_index",
    "iteration_duration_seconds",
    "rank_info",
    "step_summary_valid",
    "step_start_timestamp_seconds",
    "step_end_timestamp_seconds",
)
IMPORT = "http://127.0.0.1:8480/insert/10/prometheus/api/v1/import"


def options(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--level", choices=(*LEVELS, "all"), default="l1")
    p.add_argument("--job", default="synthetic")
    p.add_argument("--ranks", type=int, default=16)
    p.add_argument("--steps", type=int, default=100)
    p.add_argument("--per-node", type=int, default=8)
    p.add_argument("--period-ms", type=int, default=12292)
    p.add_argument("--jitter", type=float, default=0.05, help="maximum fraction of Step period spent waiting")
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--end", type=int, default=int(time.time() * 1000), help="last Step boundary in Unix ms")
    p.add_argument("--beats", type=int, default=3)
    p.add_argument("--beat-ms", type=int, default=15000)
    p.add_argument("--heartbeat-only", action="store_true")
    target = p.add_mutually_exclusive_group()
    target.add_argument("--output", help="JSONL file, defaults to stdout")
    target.add_argument("--dry-run", action="store_true")
    target.add_argument("--import-local", action="store_true", help="inside disposable Center only")
    a = p.parse_args(argv)
    if a.heartbeat_only:
        a.steps = 0
    if not re.fullmatch(r"[a-zA-Z0-9_.-]+", a.job):
        p.error("invalid job")
    if not 1 <= a.ranks <= 100000 or min(a.per_node, a.period_ms, a.beat_ms) <= 0:
        p.error("expected 1..100000 ranks and positive node size and intervals")
    if not 0 <= a.jitter < 1 or a.beats < 0 or (a.beats == 0 if a.heartbeat_only else a.steps <= 0):
        p.error("invalid jitter or sample count")
    return a


def manifest(a):
    nodes = (a.ranks + a.per_node - 1) // a.per_node
    extra = sum(1 for _ in step_metrics(a.level, 0, a.per_node, [1], [a.period_ms]))
    step_series = (len(METRICS) + extra) * a.ranks
    topology = len(groups(0, a.per_node)) * a.ranks if a.steps and extra else 0
    beat_series = nodes + a.ranks
    return dict(
        job=a.job,
        level=a.level,
        ranks=a.ranks,
        per_node=a.per_node,
        nodes=nodes,
        last=a.steps,
        start=a.end - a.steps * a.period_ms,
        end=a.end,
        period=a.period_ms,
        seed=a.seed,
        jitter=a.jitter,
        beats=a.beats,
        beat_ms=a.beat_ms,
        series=step_series * bool(a.steps) + topology + beat_series * bool(a.beats),
        samples=step_series * a.steps + topology + beat_series * a.beats,
    )


def node_ip(node):
    return f"10.{node // 62500}.{node // 250 % 250}.{node % 250 + 1}"


def rows(a, ranks=None):
    def series(name, labels, ts, values):
        metric = dict(labels, __name__="msmonitor_" + name, job_name=a.job)
        return dict(metric=metric, timestamps=ts, values=values)

    origin = a.end - a.steps * a.period_ms
    if ranks is None:
        ranks = range(a.ranks)
    for rank in ranks:
        rng = random.Random(f"{a.seed}/{rank}")
        labels = {"rank": str(rank)}
        # Each Rank starts at the same barrier and waits after finishing.
        for first in range(0, a.steps, 500):
            ids = list(range(first + 1, min(first + 500, a.steps) + 1))
            starts = [origin + (i - 1) * a.period_ms for i in ids]
            durations = [a.period_ms - int(rng.random() * a.jitter * a.period_ms) for _ in ids]
            ends = [s + d for s, d in zip(starts, durations)]
            ones = [1] * len(ids)
            values = (
                ids,
                [d / 1000 for d in durations],
                ones,
                ones,
                [s / 1000 for s in starts],
                [e / 1000 for e in ends],
            )
            for name, vs in zip(METRICS, values):
                yield series(name, labels, ends, vs)
            if a.level != "l1" and first == 0:
                for name, group in groups(rank, a.per_node).items():
                    yield series("comm_group_member", dict(labels, group_name=name, comm_group=group), ends[:1], [1])
            for name, dimensions, vs in step_metrics(a.level, rank, a.per_node, ids, durations):
                yield series(name, {**labels, **dimensions}, ends, vs)
        node, local = divmod(rank, a.per_node)
        ip = node_ip(node)
        for first in range(0, a.beats, 500):
            ts = [a.end - i * a.beat_ms for i in reversed(range(max(0, a.beats - first - 500), a.beats - first))]
            vs = [t / 1000 for t in ts]
            if local == 0:
                yield series("process_heartbeat", {"node_ip": ip}, ts, vs)
            yield series("rank_heartbeat", dict(labels, node_ip=ip), ts, vs)


def batches(ranks, process):
    """Run bounded, disjoint batches in the disposable Center, outside the timers."""
    size = 256
    if ranks <= size:
        yield process(range(ranks))
        return
    chunks = [range(start, min(start + size, ranks)) for start in range(0, ranks, size)]
    with ProcessPoolExecutor(max_workers=min(4, len(chunks))) as pool:
        yield from pool.map(process, chunks)


def write_rows(a, output, ranks):
    def flush():
        if a.import_local:
            with urlopen(IMPORT, bytes(buf), timeout=90) as response:
                if response.status != 204:
                    raise RuntimeError(f"import failed: {response.status}")
        else:
            output.write(buf)
        buf.clear()

    buf = bytearray()
    count = 0
    for row in rows(a, ranks):
        count += len(row["values"])
        buf.extend((json.dumps(row, separators=(",", ":"), allow_nan=False) + "\n").encode())
        if len(buf) >= 4000000:
            flush()
    if buf:
        flush()
    return count


def emit(a, output):
    if a.import_local and a.steps:
        count = 0
        expected = manifest(a)["samples"]
        for i, written in enumerate(batches(a.ranks, partial(write_rows, a, None)), 1):
            count += written
            if i % 4 == 0:
                print(f"{a.job} imported {count:,}/{expected:,} samples", file=sys.stderr, flush=True)
    else:
        count = write_rows(a, output, range(a.ranks))
    if count != manifest(a)["samples"]:
        raise ValueError("sample count mismatch")


def main():
    a = options()
    if not a.dry_run:
        if a.output:
            with open(a.output, "wb") as output:
                emit(a, output)
        else:
            emit(a, sys.stdout.buffer)
    print(json.dumps(manifest(a)), file=sys.stdout if a.dry_run or a.import_local else sys.stderr)


if __name__ == "__main__":
    main()
