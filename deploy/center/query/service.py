# Copyright (c) 2026 Huawei Technologies Co.,Ltd.
# MindStudio is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""In-process queries. Keep one service per tenant to share caches and workers."""

import os
import re
from collections.abc import Iterable, Mapping
from functools import partial

from .l2 import Selection
from .l2_ranks import FIELDS as COVERAGE_FIELDS
from .operator_ranks import merge_intervals, rank_intervals, selected_operators
from .operator_trends import OPERATOR_KINDS
from .prometheus import Prometheus
from .summary import Summary


def setting_metric(name):
    value = os.environ.get(name, "")
    if value and not re.fullmatch(r"[a-zA-Z_:][a-zA-Z0-9_:]*", value):
        raise ValueError(f"{name} must name a Prometheus metric")
    return value


def nonnegative_integer(value, field):
    if isinstance(value, str) and re.fullmatch(r"[0-9]+", value.strip()):
        return int(value)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{field} 必须为非负整数")
    return value


def rank_ids(ranks):
    if isinstance(ranks, str):
        ranks = filter(None, re.split(r"[ ,，]+", ranks.strip()))
    elif not isinstance(ranks, Iterable) or isinstance(ranks, (Mapping, bytes, bytearray)):
        raise ValueError("ranks 必须是 Rank 列表或字符串")
    return {nonnegative_integer(rank, "Rank") for rank in ranks}


def operator_rank_filter(ranks):
    if isinstance(ranks, str):
        return rank_intervals(ranks)
    return merge_intervals((rank, rank) for rank in rank_ids(ranks))


def domain_selections(items, allow_source=False):
    if items is None:
        return (Selection(),)
    if not isinstance(items, list) or not items:
        raise ValueError("selections 必须是非空列表")
    result = []
    for item in items:
        if not isinstance(item, dict) or item.keys() - {"group", "framework", "source"}:
            raise ValueError("通信域筛选无效")
        domain_fields = item.keys() & {"group", "framework"}
        if len(domain_fields) > 1 or not all(isinstance(value, str) for value in item.values()):
            raise ValueError("每项请选择框架域或具体分组")
        field = next(iter(domain_fields), "")
        if field == "group" and not item[field]:
            raise ValueError("分组 ID 不能为空")
        source = item.get("source", "")
        if source and (not allow_source or source not in ("Host", "Device")):
            raise ValueError("采集来源无效")
        result.append(Selection(field, item.get(field, ""), source))
    return tuple(result)


def one_domain(items):
    views = domain_selections(items)
    if len(views) != 1:
        raise ValueError("请选择一个框架域或分组")
    return views[0]


def pagination(order, page, size, by_rank, max_size):
    if order is None:
        order = "asc" if by_rank else "desc"
    page = nonnegative_integer(page, "page")
    size = nonnegative_integer(size, "page_size")
    if order not in ("asc", "desc") or page < 1 or not 1 <= size <= max_size:
        raise ValueError("Rank 表的排序或分页参数无效")
    return order == "desc", page, size


def scope_for(job):
    if not isinstance(job, str) or not job:
        raise ValueError("请选择 job_name")
    return {"job_name": job}


def time_range(start, end):
    start, end = nonnegative_integer(start, "start"), nonnegative_integer(end, "end")
    if start > end:
        raise ValueError("时间范围无效")
    return start, end


def operator_kind(kind):
    if kind not in OPERATOR_KINDS:
        raise ValueError("算子类别无效")
    return kind


def kde_rank(rank):
    rank = str(rank)
    if not rank.isascii() or not rank.isdecimal():
        raise ValueError("Rank 必须为非负整数")
    return rank


class QueryService:
    """Shared L1–L3 queries. Times are inclusive Unix milliseconds. Results are JSON-compatible."""

    def __init__(self, url=None, *, summary=None):
        if summary is not None:
            self.summary = summary
            return
        wait = os.environ.get("MSMONITOR_REPORT_WAIT_SECONDS", "")
        if wait and not wait.isdecimal():
            raise ValueError("MSMONITOR_REPORT_WAIT_SECONDS must be a nonnegative integer")
        self.summary = Summary(
            Prometheus(url),
            setting_metric("MSMONITOR_EXPECTED_RANKS_METRIC"),
            setting_metric("MSMONITOR_RECEIVED_TIMESTAMP_METRIC"),
            setting_metric("MSMONITOR_RUN_STATUS_METRIC"),
            int(wait) if wait else None,
        )

    def close(self):
        """Release worker processes after the last query."""
        self.summary.workers.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    @staticmethod
    def _window(job, start, end):
        return scope_for(job), *time_range(start, end)

    def _history(self, window):
        return partial(self.summary.group_history, *window)

    def jobs(self, start, end):
        return {"jobs": self.summary.jobs(*time_range(start, end))}

    def recent(self, job):
        return self.summary.recent(scope_for(job))

    def nodes(self, job):
        return self.summary.nodes(scope_for(job))

    def overview(self, job, start, end):
        return self.summary.overview_result(*self._window(job, start, end))

    def rank_trend(self, job, start, end, rank, *, all_steps=False):
        window = self._window(job, start, end)
        return {"rows": self.summary.rank_trend(*window, nonnegative_integer(rank, "Rank"), all_steps)}

    def groups(self, job, start, end):
        return {"groups": self.summary.group_list(*self._window(job, start, end))}

    def ranges(self, job, start, end, *, ranks=(), selections=None, progressive=False):
        return self.summary.l2(
            *self._window(job, start, end),
            "ranges",
            rank_ids(ranks),
            domain_selections(selections, allow_source=True),
            progressive=progressive,
        )

    def coverage_duration(self, job, start, end, *, ranks=(), selections=None, progressive=False):
        return self.summary.l2(
            *self._window(job, start, end),
            "coverage-duration",
            rank_ids(ranks),
            domain_selections(selections),
            progressive=progressive,
        )

    def coverage_ranks(
        self,
        job,
        start,
        end,
        step=None,
        *,
        ranks=(),
        selections=None,
        sort="uncovered_communication",
        order=None,
        page=1,
        page_size=64,
    ):
        window = self._window(job, start, end)
        if sort not in (*COVERAGE_FIELDS, "rank"):
            raise ValueError("Rank 表的排序或分页参数无效")
        return self.summary.coverage_ranks.query(
            *window,
            nonnegative_integer(step, "Step") if step is not None else None,
            rank_ids(ranks),
            domain_selections(selections),
            self._history(window),
            sort,
            *pagination(order, page, page_size, sort == "rank", 200),
        )

    def rank_search(self, job, start, end, *, q="", limit=20):
        limit = nonnegative_integer(limit, "limit")
        if not 1 <= limit <= 100:
            raise ValueError("Rank 搜索数量必须在 1 到 100 之间")
        return self.summary.search_ranks(*self._window(job, start, end), q.strip(), limit)

    def group_search(self, job, start, end, step, mode, *, selections=None, framework=None, q="", limit=20):
        limit = nonnegative_integer(limit, "limit")
        if mode not in ("frameworks", "groups", "ranks") or not 1 <= limit <= 64:
            raise ValueError("分组搜索类型或数量无效")
        window = self._window(job, start, end)
        return self.summary.operator_ranks.search(
            *window,
            nonnegative_integer(step, "Step"),
            mode,
            one_domain(selections),
            framework,
            q.strip(),
            limit,
            self._history(window),
        )

    def operator_rank_options(self, job, start, end, step, *, selections=None, ranks=""):
        window = self._window(job, start, end)
        return self.summary.operator_ranks.options(
            *window,
            nonnegative_integer(step, "Step"),
            one_domain(selections),
            operator_rank_filter(ranks),
            self._history(window),
        )

    def operator_ranks(
        self,
        job,
        start,
        end,
        step,
        operators,
        *,
        selections=None,
        ranks="",
        sort="rank",
        order=None,
        page=1,
        page_size=32,
    ):
        window = self._window(job, start, end)
        ops = selected_operators(operators)
        field = None if sort == "rank" else tuple(sort.split(":", 1))
        if field is not None and field not in ops:
            raise ValueError("Rank 算子排序字段无效")
        return self.summary.operator_ranks.query(
            *window,
            nonnegative_integer(step, "Step"),
            one_domain(selections),
            operator_rank_filter(ranks),
            ops,
            field,
            *pagination(order, page, page_size, field is None, 64),
            self._history(window),
        )

    def operator_trend_options(self, job, start, end, *, selections=None):
        window = self._window(job, start, end)
        return self.summary.domain_trends.query(*window, domain_selections(selections), self._history(window))

    def operator_trends(self, job, start, end, operators, *, kind="Kernel", selections=None):
        if not isinstance(operators, list) or not operators or not all(isinstance(x, str) and x for x in operators):
            raise ValueError("请选择算子类型")
        window = self._window(job, start, end)
        return self.summary.domain_trends.query(
            *window,
            domain_selections(selections),
            self._history(window),
            operator_kind(kind),
            tuple(dict.fromkeys(operators)),
        )

    def kde_options(self, job, start, end, step, rank, *, kind="Kernel"):
        return self.summary.kde_options(
            *self._window(job, start, end), nonnegative_integer(step, "Step"), operator_kind(kind), kde_rank(rank)
        )

    def kde(self, job, start, end, step, rank, operator, *, kind="Kernel"):
        profiles = self.summary.kde(
            *self._window(job, start, end),
            nonnegative_integer(step, "Step"),
            operator_kind(kind),
            kde_rank(rank),
            operator,
        )
        return {"profiles": profiles}
