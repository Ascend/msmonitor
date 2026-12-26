# Copyright (c) 2026 Huawei Technologies Co.,Ltd.
# MindStudio is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Step-local activity durations and job-wide rank ordering for the L2 details table."""

from bisect import bisect_right
from collections import defaultdict
from math import ceil

from .execution import ResultCache
from .l2 import (
    COVERAGE,
    DURATION,
    SCOPES,
    STEP,
    coverage_milliseconds,
    rank_match,
    reduce_rank,
    selection_plan,
)
from .prometheus import selector

FIELDS = tuple(SCOPES.split("|"))
RANK_BATCH = 1024


def is_member_at(selections, stamp):
    return any(bisect_right(times, stamp) % 2 for _, _, times in selections)


def ordered_page(items, value, descending, page, size):
    # Input is in numeric Rank order. A stable sort keeps ties in that order and missing values last.
    total = len(items)
    page = max(1, min(page, ceil(total / size)))
    offset = (page - 1) * size
    if value is None:
        if descending:
            return page, items[max(0, total - offset - size) : total - offset][::-1]
        return page, items[offset : offset + size]
    reported = sorted((item for item in items if value(item) is not None), key=value, reverse=descending)
    reported.extend(item for item in items if value(item) is None)
    return page, reported[offset : offset + size]


def step_windows(prom, series, start, end, step):
    # Return at most 256 coarse time buckets. Only read raw timestamps in a bucket
    # that contains the requested step, including disjoint retries much later.
    span = end - start + 1
    if span <= 5000:
        return [(start, end)]
    width = max(1000, ceil(span / 254))
    first = ceil(start / width) * width
    last = ceil(end / width) * width
    metric = f"{series}[{width}ms]"
    query = f"sum(count_eq_over_time({metric}, {step})) > 0"
    params = {"query": query, "start": first / 1000, "end": last / 1000, "step": width / 1000}
    rows = prom.request("query_range", params)["result"]
    ends = sorted({round(ts * 1000) for row in rows for ts, _ in row["values"]})
    return [(max(start, ts - width + 1), min(end, ts)) for ts in ends]


class CoverageRanks:
    def __init__(self, prom, workers):
        self.prom = prom
        self.workers = workers
        self.cache = ResultCache(8)

    def query(self, scope, start, end, step, ranks, views, history, sort, desc, page, size):
        key = (tuple(sorted(scope.items())), start, end, step, tuple(sorted(ranks)), views)
        step, rows = self.cache.get(key, 10, lambda: self.load(scope, start, end, step, ranks, views, history))
        value = None if sort == "rank" else lambda row: row["values"][sort]
        page, selected = ordered_page(rows, value, desc, page, size)
        return {"unit": "ms", "step": step, "total": len(rows), "page": page, "page_size": size, "rows": selected}

    def reported_ranks(self, series, start, end):
        # Label endpoints can round the requested interval to a whole day in VictoriaMetrics.
        query = f"group by (rank) (present_over_time({series}[{end - start + 1}ms]))"
        return {int(row["metric"]["rank"]) for row in self.prom.vector(query, end)}

    def latest_step(self, series, start, end):
        window = f"{series}[{end - start + 1}ms]"
        stamp = f"tlast_over_time({window})"
        # Restrict each rank's value to the latest timestamp in the window before comparing step numbers.
        rows = self.prom.vector(f"max(last_over_time({window}) and ({stamp} == scalar(max({stamp}))))", end)
        return int(float(rows[0]["value"][1])) if rows else None

    def load(self, scope, start, end, step, ranks, views, history):
        filters = {**scope, "rank=~": "[0-9]+"}
        series = selector([STEP], filters)
        if step is None:
            step = self.latest_step(series, start, end)
            if step is None:
                return None, []
        if step < 0:
            return None, []
        known = self.reported_ranks(series, start, end)
        if ranks:
            known.intersection_update(ranks)
        history_needed = all(view.field for view in views)
        defaults, members = selection_plan(history() if history_needed else {}, views)
        if not defaults:
            known.intersection_update(members)
        # Only send the timestamps of the chosen step to the workers. Keep all
        # retries for one rank in one batch even when they span distant buckets.
        stamps = defaultdict(dict)
        last_stamp = None
        for bucket, (left, right) in enumerate(step_windows(self.prom, series, start, end, step) if known else ()):
            for item in self.prom.matrix([STEP], filters, left, right):
                rank = int(item["metric"]["rank"])
                for ts, value in item["values"]:
                    if float(value) == step:
                        last_stamp = ts if last_stamp is None else max(ts, last_stamp)
                        if rank in known:
                            stamps[rank].setdefault(bucket, set()).add(ts)
        at = end if last_stamp is None else round(last_stamp * 1000)
        selected = {}
        for rank in sorted(known):
            reports = stamps.get(rank, {})
            if not defaults:
                if reports:
                    reports = {
                        bucket: {ts for ts in times if is_member_at(members[rank], round(ts * 1000))}
                        for bucket, times in reports.items()
                    }
                    if not any(reports.values()):
                        continue
                elif not is_member_at(members[rank], at):
                    continue
            selected[rank] = reports

        def batches():
            ordered = list(selected)
            for offset in range(0, len(ordered), RANK_BATCH):
                batch = ordered[offset : offset + RANK_BATCH]
                yield scope, step, {rank: selected[rank] for rank in batch}

        parts = self.workers.map(activity_partition, batches(), parallel=len(selected) > RANK_BATCH)
        return step, [row for part in parts for row in part]


def activity_partition(prom, scope, step, selected):
    data = defaultdict(list)
    buckets = defaultdict(dict)
    for rank, reports in selected.items():
        for bucket, times in reports.items():
            if times:
                buckets[bucket][rank] = times
                data[rank].append(({"__name__": STEP}, [(ts, step) for ts in times]))
    for wanted in buckets.values():
        stamps = [ts for times in wanted.values() for ts in times]
        start, end = round(min(stamps) * 1000), round(max(stamps) * 1000)
        filters = {**scope, **rank_match(wanted), "scope=~": SCOPES + "|"}
        for item in prom.matrix([DURATION, COVERAGE], filters, start, end):
            labels = item["metric"]
            rank = int(labels["rank"])
            times = wanted.get(rank, ())
            matching = [(ts, value) for ts, value in item["values"] if ts in times]
            if matching:
                data[rank].append((labels, matching))
    rows = []
    for rank in selected:
        values = defaultdict(dict)
        if rank in data:
            reduce_rank(coverage_milliseconds(data[rank]), True, {step}, None, values, {})
        stats = values.get(step, {})
        rows.append(
            {"rank": rank, "values": {name: stats[name]["value"] if name in stats else None for name in FIELDS}}
        )
    return rows
