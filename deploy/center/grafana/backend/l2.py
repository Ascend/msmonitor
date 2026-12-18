# Copyright (c) 2026 Huawei Technologies Co.,Ltd.
# MindStudio is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Bounded, step-exact aggregation of the L2 time series."""

from bisect import bisect_right
from collections import OrderedDict, defaultdict
from concurrent.futures import Future, ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from functools import lru_cache, partial
from itertools import islice, repeat
from math import isfinite
from multiprocessing import get_context
import logging
import os
from pathlib import Path
from re import escape
from typing import NamedTuple
from threading import Lock
from time import monotonic, time

from prometheus import PREFIX, Prometheus, selector

STEP = PREFIX + "step_index"
DURATION = PREFIX + "iteration_duration_seconds"
COVERAGE = PREFIX + "activity_coverage_ratio"
RANGE_SUM = PREFIX + "range_time_sum_seconds"
RANGE_CALLS = PREFIX + "range_calls"
SCOPES = "overlap|uncovered_communication|communication|kernel_active|observed_free"
TILE_MS = 300_000
RANK_BATCH_BUDGET_MS = 320_000_000


class ResultCache:
    """Share in-flight work; keep only small completed query results, never raw matrices."""

    def __init__(self, limit):
        self.entries = OrderedDict()
        self.pending = {}
        self.limit = limit
        self.lock = Lock()

    def get(self, key, ttl, load):
        with self.lock:
            if key in self.entries:
                expires, value = self.entries[key]
                if monotonic() < expires:
                    self.entries.move_to_end(key)
                    return value
                del self.entries[key]
            future = self.pending.get(key)
            owner = future is None
            if owner:
                future = self.pending[key] = Future()
        if not owner:
            return future.result()
        try:
            value = load()
        except BaseException as error:
            with self.lock:
                future.set_exception(error)
                del self.pending[key]
            raise
        with self.lock:
            self.entries[key] = monotonic() + ttl, value
            while len(self.entries) > self.limit:
                self.entries.popitem(last=False)
            future.set_result(value)
            del self.pending[key]
        return value


class Selection(NamedTuple):
    field: str = ""
    value: str = ""
    source: str = ""


def selection_plan(history, selections):
    """Index selected domains by ID/name, and keep only membership transitions for each rank."""
    defaults = [(i, item.source, None) for i, item in enumerate(selections) if not item.field]
    by_id, by_name = defaultdict(list), defaultdict(list)
    for i, item in enumerate(selections):
        if item.field:
            (by_id if item.field == "group" else by_name)[item.value].append(i)
    members = {}
    if by_id or by_name:
        for rank, snapshots in history.items():
            changes = defaultdict(list)
            previous = set()
            for i, stamp in enumerate(sorted(snapshots)):
                # One rank contributes only once to a framework, even across overlapping groups.
                active = set()
                for ident, name in snapshots[stamp].items():
                    active.update(by_id.get(ident, ()))
                    active.update(by_name.get(name, ()))
                for idx in active ^ previous:
                    changes[idx].append(-1 if i == 0 else stamp)
                previous = active
            if changes:
                members[rank] = [(idx, selections[idx].source, times) for idx, times in changes.items()]
    return defaults, members


def numeric_ranks(labels):
    return {int(label) for label in labels if label.isascii() and label.isdecimal()}


def cache_ttl(end, live_ttl=10):
    return 120 if end < time() * 1000 - 120_000 else live_ttl


def rank_match(ranks):
    return {"rank=~": "0*(" + "|".join(map(str, ranks)) + ")"}


def add_stat(values, name, total, weight):
    average = total / weight
    stat = values.get(name)
    if stat is None:
        values[name] = {"value": total, "count": weight, "ranks": 1, "min": average, "max": average}
    else:
        stat["value"] += total
        stat["count"] += weight
        stat["ranks"] += 1
        if average < stat["min"]:
            stat["min"] = average
        if average > stat["max"]:
            stat["max"] = average


def reduce_simple(series, coverage, index, result):
    """Direct path for one device or one sum/count pair per rank/name with no retried step."""
    if len(index) != len(set(index.values())):
        return False
    columns = {}
    for labels, samples in series:
        metric = labels["__name__"]
        if metric == STEP:
            continue
        name = labels.get("scope" if coverage else "range_name", "")
        if not name:
            continue
        key = name, metric
        if key in columns:
            return False
        columns[key] = labels, samples

    if not coverage:
        for (name, metric), (labels, calls) in columns.items():
            if metric != RANGE_CALLS:
                continue
            pair = columns.get((name, RANGE_SUM))
            if pair is None:
                continue
            other, durations = pair
            if (labels.get("source"), labels.get("domain")) != (other.get("source"), other.get("domain")):
                return False
            if len(calls) != len(durations) or any(c[0] != d[0] for c, d in zip(calls, durations)):
                return False

    for (name, metric), (_, samples) in columns.items():
        if coverage:
            for stamp, raw in samples:
                step = index.get(stamp)
                value = float(raw)
                if step is not None and value >= 0 and isfinite(value):
                    add_stat(result[step], name, value, 1)
        elif metric == RANGE_CALLS and (name, RANGE_SUM) in columns:
            for (stamp, raw), (_, seconds) in zip(samples, columns[name, RANGE_SUM][1]):
                step = index.get(stamp)
                weight, total = float(raw), float(seconds) * 1000
                if step is not None and weight > 0 and total >= 0 and isfinite(total) and isfinite(weight):
                    add_stat(result[step], name, total, weight)
    return True


def reduce_rank(series, coverage, steps, changes, result, bounds):
    index = {}
    for labels, samples in series:
        if labels["__name__"] != STEP:
            continue
        for stamp, raw in samples:
            val = float(raw)
            if val >= 0 and val.is_integer() and (not steps or val in steps):
                step = int(val)
                ts = round(stamp * 1000)
                span = bounds.get(step)
                if span is None:
                    bounds[step] = [ts, ts]
                else:
                    if ts < span[0]:
                        span[0] = ts
                    if ts > span[1]:
                        span[1] = ts
                if changes is None or bisect_right(changes, ts) % 2:
                    index[stamp] = step
    if not index or reduce_simple(series, coverage, index, result):
        return
    # Keep the latest report for each logical series and step.
    latest = {}
    for labels, samples in series:
        metric = labels["__name__"]
        if metric == STEP:
            continue
        name = labels.get("scope" if coverage else "range_name", "")
        if not name:
            continue
        dim = labels.get("device", "") if coverage else (labels.get("source"), labels.get("domain"))
        points = latest.setdefault((name, dim, metric), {})
        for stamp, raw in samples:
            step = index.get(stamp)
            if step is None:
                continue
            value = float(raw)
            if value < 0 or not isfinite(value):
                continue
            prev = points.get(step)
            if prev is None or stamp >= prev[0]:
                points[step] = stamp, value
    by_name = defaultdict(dict)
    for (name, dim, metric), points in latest.items():
        if metric == RANGE_SUM:
            continue
        totals = by_name[name]
        durations = latest.get((name, dim, RANGE_SUM), {}) if not coverage else None
        for step, (stamp, value) in points.items():
            if coverage:
                amount, weight = value, 1
            else:
                duration = durations.get(step)
                if value <= 0 or duration is None or duration[0] != stamp:
                    continue
                amount, weight = duration[1] * 1000, value
            prev = totals.get(step)
            totals[step] = (amount + prev[0], weight + prev[1]) if prev else (amount, weight)
    for name, totals in by_name.items():
        for step, (amount, weight) in totals.items():
            if coverage:
                add_stat(result[step], name, amount / weight, 1)
            else:
                add_stat(result[step], name, amount, weight)


@lru_cache(maxsize=1)
def worker_count():
    cpus = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count() or 1
    try:
        quota, period = Path("/sys/fs/cgroup/cpu.max").read_text(encoding="ascii").split()
        if quota != "max":
            cpus = min(cpus, max(1, int(quota) // int(period)))
    except (OSError, ValueError) as error:
        logging.debug("Could not read cgroup cpu limit: %s", error)
    try:
        # Keep room for the HTTP process and sibling services in small center containers.
        limit = int(Path("/sys/fs/cgroup/memory.max").read_text(encoding="ascii"))
        cpus = min(cpus, max(1, (limit // (1024 * 1024) - 128) // 96))
    except (OSError, ValueError) as error:
        logging.debug("Could not read cgroup memory limit: %s", error)
    return min(4, cpus)


def coverage_milliseconds(series):
    """Reconstruct device interval lengths from the exact step that supplied the denominator."""
    durations = {}
    for labels, samples in series:
        if labels["__name__"] == DURATION:
            for stamp, raw in samples:
                length_ms = float(raw) * 1000
                if length_ms > 0 and isfinite(length_ms):
                    durations[stamp] = length_ms
    result = []
    for labels, samples in series:
        metric = labels["__name__"]
        if metric == STEP:
            result.append((labels, samples))
        elif metric == COVERAGE:
            lengths = []
            for stamp, raw in samples:
                ratio = float(raw)
                if stamp in durations and 0 <= ratio <= 1:
                    lengths.append((stamp, ratio * durations[stamp]))
            result.append((labels, lengths))
    return result


def partition(prom, metrics, filters, start, end, coverage, changes, steps, defaults):
    by_rank = defaultdict(list)
    for series in prom.matrix(metrics, filters, start, end):
        labels = series["metric"]
        by_rank[int(labels["rank"])].append((labels, series["values"]))
    by_selection, bounds = defaultdict(lambda: defaultdict(dict)), {}
    for rank, series in by_rank.items():
        if coverage:
            series = coverage_milliseconds(series)
        by_source = {"": series}
        for idx, source, times in (*defaults, *changes.get(rank, ())):
            if source not in by_source:
                by_source[source] = [
                    (labels, samples)
                    for labels, samples in series
                    if labels["__name__"] == STEP or labels.get("source") == source
                ]
            reduce_rank(by_source[source], coverage, steps, times, by_selection[idx], bounds)
    values = defaultdict(dict)
    for idx, rows in by_selection.items():
        for step, stats in rows.items():
            values[step].update(((idx, name), stat) for name, stat in stats.items())
    return values, bounds


def remote_partition(url, args):
    prom = Prometheus()
    prom.url = url
    return partition(prom, *args)


def merge_partition(result, bounds, part):
    values, spans = part
    for step, (first, last) in spans.items():
        if step in bounds:
            first, last = min(first, bounds[step][0]), max(last, bounds[step][1])
        bounds[step] = first, last
    for step, names in values.items():
        target = result[step]
        for name, stat in names.items():
            if name not in target:
                target[name] = stat
                continue
            merged = target[name]
            for field in ("value", "ranks", "count"):
                merged[field] += stat[field]
            merged["min"] = min(merged["min"], stat["min"])
            merged["max"] = max(merged["max"], stat["max"])


class PageScan:
    def __init__(self, iterator):
        self.lock = Lock()
        self.iterator = iterator
        self.result = None
        self.expires = monotonic() + 90


class L2Queries:
    def __init__(self, prom):
        self.prom = prom
        self.cache = ResultCache(256)
        self.meta = ResultCache(32)
        self.pages = OrderedDict()
        self.page_lock = Lock()
        self.pool = None
        self.pool_lock = Lock()

    def parallel_partitions(self, batches, worker=remote_partition):
        workers = worker_count()
        with self.pool_lock:
            if self.pool is None:
                self.pool = ProcessPoolExecutor(max_workers=workers, mp_context=get_context("spawn"))
            pool = self.pool
        try:
            # Executor.map on Python 3.12 submits its whole input eagerly.
            while window := tuple(islice(batches, 2 * workers)):
                yield from pool.map(worker, repeat(self.prom.url), window)
        except BrokenProcessPool:
            with self.pool_lock:
                if self.pool is pool:
                    self.pool = None
                    pool.shutdown(wait=False, cancel_futures=True)
            raise

    def latest(self, scope, start, end):
        def find():
            series = selector([STEP], {**scope, "rank=~": "[0-9]+"})
            rows = self.prom.vector(f"max(tlast_over_time({series}[{end - start + 1}ms]))", end)
            return min(end, round(float(rows[0]["value"][1]) * 1000)) if rows else None

        return self.meta.get(("latest", tuple(sorted(scope.items())), start, end), 5, find)

    def observed_steps(self, scope, start, end, ranks):
        filters = {**scope, **(rank_match(sorted(ranks)) if ranks else {"rank=~": "[0-9]+"})}
        series = selector([STEP], filters)

        def read_window(since, until):
            expression = f'group by (step_id) (count_values_over_time("step_id",{series}[{until - since + 1}ms]))'
            rows = self.prom.vector(expression, until)
            return {int(v) for row in rows if (v := row["metric"].get("step_id", "")).isdecimal()}

        observed = set()
        # Preserve empty rows for steps reported only by ranks outside the selected group.
        for since in range(start, end + 1, TILE_MS):
            until = min(end, since + TILE_MS - 1)
            observed.update(self.meta.get(("steps", series, since, until), 15, partial(read_window, since, until)))
        return observed

    def block(self, scope, start, end, mode, ranks, restricted, changes, steps, defaults, sources):
        coverage = mode != "ranges"
        metrics = [STEP, COVERAGE, DURATION] if coverage else [STEP, RANGE_SUM, RANGE_CALLS]
        filters = dict(scope)
        # Include unlabeled step series alongside the selected metric dimensions.
        if coverage:
            filters["scope=~"] = SCOPES + "|"
        elif sources and "" not in sources:
            filters["source=~"] = "|".join(map(escape, sorted(sources))) + "|"
        result, bounds = defaultdict(dict), {}
        batch_size = max(16, min(2048, RANK_BATCH_BUDGET_MS // max(1, end - start + 1)))

        def batches():
            for i in range(0, len(ranks), batch_size):
                batch = ranks[i : i + batch_size]
                rank_filter = rank_match(batch) if restricted or len(ranks) > batch_size else {"rank=~": "[0-9]+"}
                members = {r: changes[r] for r in batch if r in changes}
                yield metrics, {**filters, **rank_filter}, start, end, coverage, members, steps, defaults

        if isinstance(self.prom, Prometheus) and len(ranks) > batch_size and worker_count() > 1:
            parts = self.parallel_partitions(batches())
        else:
            parts = (partition(self.prom, *args) for args in batches())
        for part in parts:
            merge_partition(result, bounds, part)
        for values in result.values():
            for stat in values.values():
                stat["value"] /= stat["count"]
        return result, bounds

    def query(self, scope, start, end, mode, ranks, selections, history, progressive=False):
        args = scope, start, end, mode, ranks, selections, history
        if not progressive:
            return next(self.scan(*args, progressive=False))
        key = (tuple(sorted(scope.items())), start, end, mode, tuple(sorted(ranks)), selections)
        # One bounded piece of work per request. Closing a tab stops further scans.
        # Use a sliding lifetime for an active scan. Completed snapshots expire quickly.
        with self.page_lock:
            scan = self.pages.get(key)
            if scan is None or scan.expires < monotonic():
                scan = self.pages[key] = PageScan(self.scan(*args, progressive=True))
            self.pages.move_to_end(key)
            while len(self.pages) > 24:
                self.pages.popitem(last=False)
        with scan.lock:
            if scan.iterator is not None:
                try:
                    scan.result = next(scan.iterator)
                except BaseException:
                    with self.page_lock:
                        if self.pages.get(key) is scan:
                            del self.pages[key]
                    raise
                if not scan.result.get("partial"):
                    scan.iterator = None
                scan.expires = monotonic() + (90 if scan.iterator is not None else 5)
            return scan.result

    def scan(self, scope, start, end, mode, ranks, views, history, progressive):
        scope_key = tuple(sorted(scope.items()))

        def labels(metric, name):
            return self.meta.get(
                (scope_key, start, end, metric, name), 15, lambda: self.prom.labels(metric, name, scope, start, end)
            )

        available = sorted(labels(RANGE_SUM, "range_name")) if mode == "ranges" else []
        has_domains = any(view.field for view in views)
        defaults, changes = selection_plan(history() if has_domains else {}, views)
        sources = {view.source for view in views}
        restricted = bool(not defaults or ranks)
        if not defaults:
            candidates = sorted(changes.keys() & ranks if ranks else changes)
        elif ranks:
            candidates = sorted(ranks)
        else:
            candidates = sorted(numeric_ranks(labels(STEP, "rank")))
        query_key = (scope_key, mode, tuple(sorted(ranks)), views)
        result, spans, conflicts, observed = {}, {}, set(), set()

        def read(left, right, selection):
            # Group membership is evaluated at each sample's timestamp for this request's snapshot range.
            key = (query_key, left, right, tuple(sorted(selection)), (start, end) if has_domains else None)

            def load():
                batch_ranks = candidates
                if not restricted and left < start:
                    batch_ranks = sorted(numeric_ranks(self.prom.labels(STEP, "rank", scope, left, right)))
                return self.block(
                    scope, left, right, mode, batch_ranks, restricted, changes, selection, defaults, sources
                )

            return self.cache.get(key, cache_ttl(right, live_ttl=5), load)

        def rows():
            output = []
            for step in sorted(spans.keys() | observed):
                series = [{} for _ in views]
                for (idx, name), stats in result.get(step, {}).items():
                    series[idx][name] = stats
                output.append({"step": step, "series": series})
            return output

        right = end
        first = progressive and not restricted and end - start > TILE_MS
        if first:
            last_sample = self.latest(scope, start, end)
            right = last_sample if last_sample is not None else start - 1
        started = monotonic()
        while right >= start:
            tile_start = right // TILE_MS * TILE_MS
            left = max(start, right - 3_600_000 + 1) if restricted and len(candidates) <= 32 else max(start, tile_start)
            if first:
                left = max(left, right - 25_000)
                first = False
            # Reuse the leading historical tile as the time picker slides. Only steps cut
            # by the requested boundary need a new exact query.
            fetch_left = tile_start if not restricted and left == start and start < end - TILE_MS else left
            values, bounds = read(fetch_left, right, ())
            if not defaults:
                observed.update(self.observed_steps(scope, left, right, ranks))
            for step, span in bounds.items():
                if span[1] < left:
                    continue
                if span[0] < left:
                    conflicts.add(step)
                    span = (left, span[1])
                if step in spans:
                    conflicts.add(step)
                    spans[step] = (min(spans[step][0], span[0]), max(spans[step][1], span[1]))
                else:
                    spans[step] = span
                result[step] = values.get(step, {})
            right = left - 1
            if progressive and right >= start and monotonic() - started >= 0.25:
                yield {"names": available, "rows": rows(), "partial": True}
                started = monotonic()
        # A step can straddle two tiles or be retried much later. Re-read just its span so that
        # extrema, counts, device means and latest-per-series semantics remain exact.
        repairs = []
        for step in sorted(conflicts, key=lambda s: spans[s][0]):
            first, last = spans[step]
            if repairs and first <= repairs[-1][1]:
                repairs[-1][1] = max(repairs[-1][1], last)
                repairs[-1][2].add(step)
            else:
                repairs.append([first, last, {step}])
        for first, last, affected in repairs:
            values, _ = read(first, last, affected)
            for step in affected:
                result[step] = values.get(step, {})
            if progressive and monotonic() - started >= 0.25:
                yield {"names": available, "rows": rows(), "partial": True}
                started = monotonic()
        yield {"names": available, "rows": rows()}
