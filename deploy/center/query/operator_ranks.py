# Copyright (c) 2026 Huawei Technologies Co.,Ltd.
# MindStudio is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Paged, step-exact comparisons of operator totals for the ranks of one domain."""

import re
from bisect import bisect_right
from collections import Counter, defaultdict
from heapq import nsmallest
from math import inf
from urllib.parse import quote_plus

from .execution import ResultCache, cache_ttl
from .l2 import STEP, rank_match, selection_plan
from .l2_ranks import RANK_BATCH, ordered_page, step_windows
from .operator_trends import (
    OP_STEP,
    OP_TOTAL,
    OPERATOR_KINDS,
    aligned_operator_durations,
    newer,
    rank_id,
    trend_filters,
)
from .prometheus import PartitionBudget, PrometheusError, selector, series_limit


def rank_intervals(text):
    """Keep large ranges as intervals; never expand user input into a set of ranks."""
    if not text.strip():
        return ()
    intervals = []
    for part in re.split(r"[,，]", text):
        match = re.fullmatch(r"\s*([0-9]+)(?:\s*-\s*([0-9]+))?\s*", part)
        if not match:
            raise ValueError("请输入 Rank ID 或区间，例如 0,2-15,37")
        first = int(match[1])
        last = first if match[2] is None else int(match[2])
        if last < first:
            raise ValueError("Rank 区间结束值必须大于等于起始值")
        intervals.append((first, last))
    return merge_intervals(intervals)


def merge_intervals(intervals):
    merged = []
    for first, last in sorted(intervals):
        if merged and first <= merged[-1][1] + 1:
            merged[-1] = merged[-1][0], max(merged[-1][1], last)
        else:
            merged.append((first, last))
    return tuple(merged)


def in_range(rank, intervals):
    if not intervals:
        return True
    pos = bisect_right(intervals, (rank, inf))
    return pos > 0 and rank <= intervals[pos - 1][1]


def selected_operators(by_kind):
    if not isinstance(by_kind, dict) or set(by_kind) - set(OPERATOR_KINDS):
        raise ValueError("算子类别无效")
    pairs = []
    for kind, names in by_kind.items():
        if not isinstance(names, list) or not all(isinstance(name, str) and name for name in names):
            raise ValueError("请选择算子类型")
        pairs.extend((kind, name) for name in dict.fromkeys(names))
    if not pairs:
        raise ValueError("请至少选择一种算子")
    return tuple(pairs)


def page_result(ranks, values, operators, step, sort, desc, page, size):
    total = len(ranks)
    value = None if sort is None else lambda rank: values.get(rank, {}).get(sort)
    page, page_ranks = ordered_page(ranks, value, desc, page, size)
    overview_op = sort or operators[0]
    overview = []
    if total > 32:
        for i in range(32):
            bucket = ranks[i * total // 32 : (i + 1) * total // 32]
            points = ((values[rank][overview_op], -rank) for rank in bucket if overview_op in values.get(rank, {}))
            peak = max(points, default=None)
            overview.append(
                {
                    "first": bucket[0],
                    "last": bucket[-1],
                    "count": len(bucket),
                    "max_ms": peak[0] if peak else None,
                    "max_rank": -peak[1] if peak else None,
                }
            )
    rows = []
    for rank in page_ranks:
        row = {kind: {} for kind in OPERATOR_KINDS}
        for (kind, name), duration in values.get(rank, {}).items():
            row[kind][name] = duration
        rows.append({"rank": rank, "values": row})
    return {
        "unit": "ms",
        "step": step,
        "total": total,
        "reported": len(values),
        "page": page,
        "page_size": size,
        "rows": rows,
        "max_ms": max((max(row.values()) for row in values.values()), default=None),
        "overview_operator": {"kind": overview_op[0], "name": overview_op[1]},
        "overview": overview,
    }


class OperatorRanks:
    def __init__(self, prom, step_query, workers):
        self.workers = workers
        self.prom = prom
        self.step_query = step_query
        self.metadata = ResultCache(8)
        self.plans = ResultCache(4)
        self.data = ResultCache(4)

    def step_stamps(self, scope, start, end, step):
        key = ("stamps", tuple(sorted(scope.items())), start, end, step)

        def load():
            filters = {**scope, "rank=~": "[0-9]+"}
            series = selector([STEP], filters)
            stamps = defaultdict(set)
            latest = None
            for left, right in step_windows(self.prom, series, start, end, step):
                for _, label, ts, value in self.prom.rows([STEP], filters, left, right):
                    if value == step and (rank := rank_id(label)) is not None:
                        stamps[rank].add(ts)
                        latest = ts if latest is None else max(latest, ts)
            return stamps, end if latest is None else latest

        return self.metadata.get(key, cache_ttl(end), load)

    def view_ranks(self, scope, start, end, step, view, history):
        if view.field:
            groups, families, _ = self.group_index(scope, start, end, step, history)
            return (groups if view.field == "group" else families).get(view.value, ())
        key = ("ranks", tuple(sorted(scope.items())), start, end)
        series = selector([STEP], {**scope, "rank=~": "[0-9]+"})
        return self.metadata.get(key, cache_ttl(end), lambda: self.step_query.reported_ranks(series, start, end))

    def group_index(self, scope, start, end, step, history):
        key = ("groups", tuple(sorted(scope.items())), start, end, step)

        def load():
            stamps, at = self.step_stamps(scope, start, end, step)
            groups = defaultdict(set)
            families = defaultdict(set)
            types = defaultdict(set)
            for rank, snapshots in history().items():
                times = sorted(snapshots)
                for ts in stamps.get(rank, (at,)):
                    stamp = times[max(0, bisect_right(times, ts) - 1)]
                    for group, family in snapshots[stamp].items():
                        groups[group].add(rank)
                        families[family].add(rank)
                        types[family].add(group)
            return groups, families, types

        return self.metadata.get(key, cache_ttl(end), load)

    def member_changes(self, scope, start, end, view, history):
        key = (tuple(sorted(scope.items())), start, end, view)

        def load():
            _, members = selection_plan(history(), (view,))
            # Stable members need no transition array, even for a 100k-rank framework.
            return {
                rank: None if times == [-1] else times for rank, entries in members.items() for _, _, times in entries
            }

        return self.plans.get(key, cache_ttl(end), load)

    def options(self, scope, start, end, step, view, ranges, history):
        key = ("types", tuple(sorted(scope.items())), start, end, step, view, ranges)

        def load():
            members = self.member_changes(scope, start, end, view, history) if view.field else None
            operators = {}
            for kind in OPERATOR_KINDS:
                operators[kind] = self.step_types(scope, start, end, step, members, ranges, kind)
            return {"operators": operators}

        return self.metadata.get(key, cache_ttl(end), load)

    def search(self, scope, start, end, step, mode, view, family, q, limit, history):
        items = []
        if mode == "ranks":
            if q and not (q.isascii() and q.isdecimal()):
                return {"items": [], "more": False}
            available = self.view_ranks(scope, start, end, step, view, history)
            ranks = nsmallest(limit + 1, (r for r in available if str(r).startswith(q)))
            items = [{"id": str(rank)} for rank in ranks]
        else:
            groups, families, types = self.group_index(scope, start, end, step, history)
            candidates = families if mode == "frameworks" else groups
            choices = types.get(family, ()) if mode == "groups" and family is not None else candidates
            member = int(q) if q.isascii() and q.isdecimal() and mode == "groups" else None
            matches = (name for name in choices if q.casefold() in name.casefold() or member in candidates[name])
            for name in nsmallest(
                limit + 1, matches, key=lambda name: (name != q, member not in candidates[name], name)
            ):
                members = candidates[name]
                items.append({"id": name, "count": len(members), "sample_ranks": nsmallest(8, members)})
        return {"items": items[:limit], "more": len(items) > limit}

    def query(self, scope, start, end, step, view, ranges, operators, sort, desc, page, size, history):
        key = (tuple(sorted(scope.items())), start, end, step, view, ranges, tuple(sorted(operators)))
        ranks, values = self.data.get(
            key, cache_ttl(end), lambda: self.load(scope, start, end, step, view, ranges, operators, history)
        )
        return page_result(ranks, values, operators, step, sort, desc, page, size)

    def load(self, scope, start, end, step, view, ranges, operators, history):
        members = self.member_changes(scope, start, end, view, history) if view.field else None
        if view.field and not members:
            return [], {}
        known = self.view_ranks(scope, start, end, step, view, history)
        expected = {r for r in known if in_range(r, ranges)}
        values = defaultdict(Counter)
        for kind in OPERATOR_KINDS:
            names = [name for category, name in operators if category == kind]
            if not names:
                continue
            for rank, name, ms in self.step_samples(scope, start, end, step, members, ranges, kind, names):
                expected.add(rank)
                values[rank][kind, name] += ms
        return sorted(expected), values

    def candidates(self, filters, start, end, members, ranges):
        # Label enumeration is an index lookup. Only an exact in-window operator
        # step/sample pair admits an indexed-only rank to the returned population.
        if members is None:
            labels = self.prom.labels(OP_STEP, "rank", filters, start, end)
            # Keep the indexed spelling (including leading zeros) for literal
            # alternatives. A leading 0* regex can scan the entire operator index.
            numeric = (label for label in labels if label.isascii() and label.isdecimal())
            return sorted((label for label in numeric if in_range(int(label), ranges)), key=int)
        return sorted(rank for rank in members if in_range(rank, ranges))

    def step_types(self, scope, start, end, step, members, ranges, kind):
        filters = trend_filters(scope, kind, ())
        candidates = self.candidates(filters, start, end, members, ranges)
        # Common operators occur on many ranks. Once a type has an aligned, in-domain
        # sample at this step, no other stream of that type needs to be downloaded.
        found = set()
        offset = 0
        while offset < len(candidates):
            size = 16 if not offset and len(candidates) > RANK_BATCH else RANK_BATCH
            batch = candidates[offset : offset + size]
            previous = len(found)
            for _, name, _ in batch_samples(self.prom, filters, start, end, step, members, batch):
                found.add(name)
            offset += len(batch)
            if offset < len(candidates) and len(found) != previous:
                pattern = "|".join(map(re.escape, sorted(found)))
                # Label values are requested with GET. Keep the last safe exclusion
                # and finish scanning if a very large type list would overflow it.
                if len(quote_plus(pattern)) > 4096:
                    continue
                filters["operator_type!~"] = pattern
                # The index may cover a wider interval. Only use it to prove absence.
                if not self.prom.labels(OP_STEP, "operator_type", filters, start, end):
                    break
        return sorted(found)

    def step_samples(self, scope, start, end, step, members, ranges, kind, names):
        filters = trend_filters(scope, kind, names)
        candidates = self.candidates(filters, start, end, members, ranges)

        def batches():
            for offset in range(0, len(candidates), RANK_BATCH):
                batch = candidates[offset : offset + RANK_BATCH]
                changes = {rank: members[rank] for rank in batch} if members is not None else None
                yield filters, start, end, step, changes, batch

        for samples in self.workers.map(batch_samples, batches(), parallel=len(candidates) > RANK_BATCH):
            yield from samples


def batch_samples(prom, filters, start, end, step, members, batch):
    budget = PartitionBudget(f"operator step {step}, {len(batch)} ranks")

    def read(part):
        try:
            # Reserve a request for the window lookup. Nested matrix reads
            # share this budget across both halves.
            return budget.call(_batch_samples, prom, filters, start, end, step, members, part)
        except PrometheusError as error:
            if len(part) <= 1 or not series_limit(error):
                raise
        # Discard any windows read before the failure. Each half rebuilds its
        # own latest-sample index, so partial results are never counted twice.
        middle = len(part) // 2
        return read(part[:middle]) + read(part[middle:])

    return read(batch)


def _batch_samples(prom, filters, start, end, step, members, batch):
    ranks = rank_match(batch) if members is not None else {"rank=~": "|".join(batch)}
    matchers = {**filters, **ranks}
    metric = selector([OP_STEP], matchers)
    latest = {}
    for left, right in step_windows(prom, metric, start, end, step):
        raw = list(prom.rows([OP_STEP, OP_TOTAL], matchers, left, right))
        for number, label, ts, ms, identity in aligned_operator_durations(raw):
            if number != step or not label.get("operator_type"):
                continue
            rank = rank_id(label)
            changes = members[rank] if members is not None else None
            if changes is not None and not bisect_right(changes, ts) % 2:
                continue
            key = rank, label["operator_type"], identity
            newer(latest, key, ts, ms)
    return [(rank, name, ms) for (rank, name, _), (_, ms) in latest.items()]
