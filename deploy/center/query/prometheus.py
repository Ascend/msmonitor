# Copyright (c) 2026 Huawei Technologies Co.,Ltd.
# MindStudio is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Read Prometheus samples at their stored timestamps, without lookback or resampling."""

import json
import logging
import math
import os
from contextvars import ContextVar
from itertools import chain
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import ProxyHandler, Request, build_opener

PREFIX = "msmonitor_"
HOUR = 3_600_000
DAY = 24 * HOUR
MAX_PARTITION_REQUESTS = 128
PARTITION_SECONDS = 120
# A worker can serve unrelated batches. Only nested reads share this budget.
_active_budget = ContextVar("partition_budget", default=None)


def selector(metrics, labels):
    matchers = dict(labels)
    if len(metrics) == 1:
        matchers["__name__"] = metrics[0]
    else:
        matchers["__name__=~"] = "|".join(metrics)
    parts = []
    for name, value in matchers.items():
        if not name.endswith(("=~", "!=", "!~")):
            name += "="
        parts.append(f"{name}{json.dumps(value, ensure_ascii=False)}")
    return "{" + ",".join(parts) + "}"


class PrometheusError(Exception):
    pass


def series_limit(error):
    return "number of matching timeseries exceeds" in str(error)


class PartitionBudget:
    """Bound serial retries, including nested time windows and Rank splits."""

    def __init__(self, operation):
        self.operation = operation
        self.deadline = monotonic() + PARTITION_SECONDS
        self.requests = 0

    def remaining(self):
        seconds = self.deadline - monotonic()
        if seconds <= 0:
            self.fail("time")
        return seconds

    def fail(self, reason):
        logging.warning("Partition %s limit reached for %s after %d requests", reason, self.operation, self.requests)
        raise PrometheusError(f"分片查询超出预算 ({self.operation}, {reason}, {self.requests} requests)")

    def call(self, fn, *args):
        self.remaining()
        if self.requests >= MAX_PARTITION_REQUESTS:
            self.fail("request")
        self.requests += 1
        token = _active_budget.set(self)
        try:
            return fn(*args)
        finally:
            _active_budget.reset(token)
            self.remaining()


def rank_partitions(read, labels, prefix="", *, split_timeout=False, budget=None):
    """Retry a series-limited index scan using disjoint decimal Rank prefixes."""
    budget = budget or PartitionBudget("rank partitions")
    # VictoriaMetrics can scan a literal prefix followed by .* directly.
    # Keep the numeric constraint separate so nonnumeric ranks never overlap.
    matchers = {**labels, "rank=~": prefix + ".*", "rank!~": ".*[^0-9].*"} if prefix else labels
    try:
        rows = budget.call(read, matchers)
    except PrometheusError as error:
        limited = series_limit(error)
        timed_out = split_timeout and "context deadline exceeded" in str(error)
        if (
            not (limited or timed_out)
            or labels.get("rank=~") not in (None, "[0-9]+")
            or any(key in labels for key in ("rank", "rank!=", "rank!~"))
            or len(prefix) >= 10
        ):
            raise
    else:
        yield from rows
        return

    if prefix:
        # Longer prefixes do not include the rank equal to this prefix.
        yield from budget.call(read, {**labels, "rank=~": prefix})
    for digit in "0123456789":
        yield from rank_partitions(read, labels, prefix + digit, budget=budget)
    if not prefix and "rank=~" not in labels:
        # Read unranked heartbeats and rank="all" after the selective index scans.
        yield from budget.call(read, {**labels, "rank!~": "[0-9]+"})


class Prometheus:
    def __init__(self, url=None):
        self.url = url or os.environ.get("MSMONITOR_PROMETHEUS_URL", "http://127.0.0.1:19104")
        self.opener = build_opener(ProxyHandler({}))

    def request(self, path, params):
        data = urlencode(params, doseq=True).encode()
        url = self.url.rstrip("/") + "/api/v1/" + path
        req = Request(url, data=data) if path in ("query", "query_range") else Request(url + "?" + data.decode())
        try:
            # Allow the 30s vmselect label deadline to return its own error.
            timeout = 35 if path.startswith("label/") else 25
            budget = _active_budget.get()
            if budget is not None:
                timeout = min(timeout, budget.remaining())
            with self.opener.open(req, timeout=timeout) as response:
                return json.load(response)["data"]
        except HTTPError as error:
            try:
                detail = json.load(error).get("error", str(error))
            except ValueError:
                detail = str(error)
            raise PrometheusError(detail) from error
        except (URLError, TimeoutError) as error:
            raise PrometheusError("无法连接 Prometheus") from error

    def labels(self, metric, name, labels, start, end):
        metrics = [metric] if isinstance(metric, str) else metric
        path = f"label/{quote(name)}/values"
        budget = PartitionBudget(path)

        def read(matchers):
            params = {"match[]": selector(metrics, matchers), "start": start / 1000, "end": end / 1000}
            try:
                return self.request(path, params)
            except PrometheusError as error:
                # A cold index can time out even on a small partition. Retry
                # just that partition once, never the unpartitioned request.
                if matchers is labels or "context deadline exceeded" not in str(error):
                    raise
                return budget.call(self.request, path, params)

        # A job, range or operator name can occur in multiple partitions.
        # Only the initial unrestricted or numeric scan may split on timeout.
        rows = rank_partitions(read, labels, split_timeout=True, budget=budget)
        return list(dict.fromkeys(rows))

    def vector(self, expression, end):
        return self.request("query", {"query": expression, "time": end / 1000})["result"]

    def rows(self, metrics, labels, start, end):
        for row in self.matrix(metrics, labels, start, end):
            series = dict(row["metric"])
            metric = series.pop("__name__")
            for timestamp, value in row["values"]:
                number = float(value)
                if math.isfinite(number):
                    yield metric, series, round(timestamp * 1000), number

    def matrix(self, metrics, labels, start, end, *, budget=None):
        if end < start or not metrics:
            return
        budget = budget or _active_budget.get() or PartitionBudget(",".join(metrics))

        def read(matchers):
            expression = selector(metrics, matchers) + f"[{end - start + 1}ms]"
            try:
                return self.vector(expression, end)
            except PrometheusError as error:
                if end - start < 1000 or "too many samples" not in str(error):
                    raise
            # Only split the failed partition. Earlier ranks may already have been yielded.
            middle = (start + end) // 2
            return chain(
                self.matrix(metrics, matchers, start, middle, budget=budget),
                self.matrix(metrics, matchers, middle + 1, end, budget=budget),
            )

        yield from rank_partitions(read, labels, budget=budget)

    def windows(self, metrics, labels, start, end, width=HOUR):
        for since in range(start, end + 1, width):
            yield list(self.rows(metrics, labels, since, min(since + width - 1, end)))
