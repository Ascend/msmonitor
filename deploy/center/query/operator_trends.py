# Copyright (c) 2026 Huawei Technologies Co.,Ltd.
# MindStudio is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Step-local operator totals across the rank members of each selected domain."""

from bisect import bisect_right
from collections import Counter, defaultdict
from itertools import groupby
from operator import itemgetter
from re import escape

from .execution import ResultCache, cache_ttl
from .l2 import add_stat, merge_stats, numeric_ranks, rank_match, selection_plan
from .prometheus import HOUR, PREFIX, selector

OP_STEP = PREFIX + "operator_step_id"
OP_TOTAL = PREFIX + "operator_duration_total_seconds"
OPERATOR_KINDS = ("Kernel", "Communication")


def rank_id(labels):
    rank = labels.get("rank", "")
    return int(rank) if rank.isascii() and rank.isdecimal() else None


def step_id(value):
    return int(value) if value >= 0 and value.is_integer() else None


def aligned_operator_durations(rows):
    # rows() emits consecutive samples with the same labels. Hash the full
    # stream identity once per series, retaining the exact timestamp join.
    steps = defaultdict(dict)
    for (metric, labels), points in groupby(rows, itemgetter(0, 1)):
        if metric == OP_STEP:
            index = steps[frozenset(labels.items())]
            for _, _, stamp, value in points:
                step = step_id(float(value))
                if step is not None:
                    index[stamp] = step
    for (metric, labels), points in groupby(rows, itemgetter(0, 1)):
        if metric != OP_TOTAL or rank_id(labels) is None:
            continue
        identity = frozenset(labels.items())
        index = steps.get(identity)
        if index:
            for _, _, stamp, value in points:
                step = index.get(stamp)
                if step is not None and value >= 0:
                    yield step, labels, stamp, value * 1000, identity


def newer(mapping, key, stamp, value):
    if key not in mapping or stamp >= mapping[key][0]:
        mapping[key] = stamp, value


def operator_types(prom, filters, start, end):
    return {
        kind: sorted(
            filter(None, prom.labels(OP_TOTAL, "operator_type", {**filters, "operator_kind": kind}, start, end))
        )
        for kind in OPERATOR_KINDS
    }


def trend_filters(scope, kind, operators):
    filters = {**scope, "operator_scope": "stream", "operator_kind": kind}
    if len(operators) == 1:
        filters["operator_type"] = operators[0]
    elif operators:
        filters["operator_type=~"] = "|".join(map(escape, operators))
    return filters


def operator_batches(ranks, start, end, series_count=1):
    # Keep the cross-window retry index local to a bounded batch of ranks.
    size = max(1, min(1024, 64 * HOUR // ((end - start + 1) * series_count)))
    for offset in range(0, len(ranks), size):
        yield ranks[offset : offset + size]


class DomainOperatorTrends:
    def __init__(self, prom, workers):
        self.prom = prom
        self.workers = workers
        self.cache = ResultCache(48)

    def query(self, scope, start, end, selections, history, kind="", operators=()):
        key = (tuple(sorted(scope.items())), start, end, selections, kind, operators)

        def load():
            if not kind and any(not item.field for item in selections):
                # The union already includes every rank. Reuse the label index without
                # enumerating ranks or fetching topology for the other selections.
                filters = {**scope, "operator_scope": "stream", "rank=~": "[0-9]+"}
                return {"operators": operator_types(self.prom, filters, start, end)}
            defaults, changes = selection_plan(history() if any(item.field for item in selections) else {}, selections)
            if defaults:
                filters = trend_filters(scope, kind, operators)
                candidates = numeric_ranks(self.prom.labels(OP_STEP, "rank", filters, start, end))
            else:
                candidates = changes.keys()
            candidates = sorted(candidates)
            if not kind:
                return self.options(scope, start, end, changes, candidates)
            return self.trends(scope, start, end, defaults, changes, candidates, len(selections), kind, operators)

        return self.cache.get(key, cache_ttl(end), load)

    def options(self, scope, start, end, changes, candidates):
        names = {kind: set() for kind in OPERATOR_KINDS}
        stable, changing = [], []
        for rank in candidates:
            intervals = [times for _, _, times in changes.get(rank, ())]
            # A rank present in one selection throughout the window can use the fast
            # union by operator label. Only changing members need timestamp-level reads.
            positions = [(bisect_right(times, start), bisect_right(times, end)) for times in intervals]
            if any(first == last and first % 2 for first, last in positions):
                stable.append(rank)
            elif any(first % 2 or first < last for first, last in positions):
                changing.append(rank)
        filters = {**scope, "operator_kind=~": "|".join(OPERATOR_KINDS), "operator_scope": "stream"}
        for batch in operator_batches(stable, start, end):
            metric = selector([OP_STEP], {**filters, **rank_match(batch)})
            present = f"group by (operator_kind, operator_type) (present_over_time({metric}[{end - start + 1}ms]))"
            for row in self.prom.vector(present, end):
                labels = row["metric"]
                if labels.get("operator_type") and labels.get("operator_kind") in names:
                    names[labels["operator_kind"]].add(labels["operator_type"])
        for batch in operator_batches(changing, start, end):
            for _, labels, stamp, _ in self.prom.rows([OP_STEP], {**filters, **rank_match(batch)}, start, end):
                intervals = changes.get(rank_id(labels), ())
                if any(bisect_right(times, stamp) % 2 for _, _, times in intervals):
                    names[labels["operator_kind"]].add(labels["operator_type"])
        return {"operators": {kind: sorted(values) for kind, values in names.items()}}

    def trends(self, scope, start, end, defaults, changes, candidates, view_count, kind, operators):
        filters = trend_filters(scope, kind, operators)
        window_end = min(end, start + HOUR - 1)

        def batches():
            for batch in operator_batches(candidates, start, window_end, len(operators) * view_count):
                active = {rank: (*defaults, *changes.get(rank, ())) for rank in batch}
                yield {**filters, **rank_match(batch)}, start, end, active

        parts = self.workers.map(trend_partition, batches(), parallel=len(candidates) > 1024)
        result = defaultdict(dict)
        for part in parts:
            merge_stats(result, part)
        rows = []
        for step, stats in sorted(result.items()):
            series = [{} for _ in range(view_count)]
            for (idx, name), stat in stats.items():
                stat["value"] /= stat["ranks"]
                series[idx][name] = stat
            rows.append({"step": step, "series": series})
        return {"unit": "ms", "rows": rows}

    @staticmethod
    def rank_totals(windows, active):
        # A later retry outside a selection must not erase its earlier in-domain
        # sample. Align the step first, then keep the latest logical stream per view.
        streams = defaultdict(dict)
        for window in windows:
            for step, labels, stamp, duration, key in aligned_operator_durations(window):
                rank = rank_id(labels)
                identity = rank, labels["operator_type"], key
                samples = streams[identity]
                for idx, _, times in active.get(rank, ()):
                    if times is not None and bisect_right(times, stamp) % 2 == 0:
                        continue
                    newer(samples, (step, idx), stamp, duration)
        totals = defaultdict(Counter)
        for (rank, name, _), samples in streams.items():
            for (step, idx), (_, duration) in samples.items():
                totals[rank][step, idx, name] += duration
        return totals.values()


def trend_partition(prom, filters, start, end, active):
    # Keep all windows of a rank together for retries. Return only reduced statistics.
    windows = prom.windows([OP_STEP, OP_TOTAL], filters, start, end, width=HOUR)
    result = defaultdict(dict)
    for rank_values in DomainOperatorTrends.rank_totals(windows, active):
        for (step, idx, name), total in rank_values.items():
            add_stat(result[step], (idx, name), total, 1)
    return result
