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
import math
import os
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import ProxyHandler, Request, build_opener

PREFIX = "msmonitor_"
HOUR = 3_600_000
DAY = 24 * HOUR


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


class Prometheus:
    def __init__(self, url=None):
        self.url = url or os.environ.get("MSMONITOR_PROMETHEUS_URL", "http://127.0.0.1:19104")
        self.opener = build_opener(ProxyHandler({}))

    def request(self, path, params):
        data = urlencode(params, doseq=True).encode()
        url = self.url.rstrip("/") + "/api/v1/" + path
        req = Request(url, data=data) if path in ("query", "query_range") else Request(url + "?" + data.decode())
        try:
            with self.opener.open(req, timeout=25) as response:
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
        return self.request(
            f"label/{quote(name)}/values",
            {
                "match[]": selector(metrics, labels),
                "start": start / 1000,
                "end": end / 1000,
            },
        )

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

    def matrix(self, metrics, labels, start, end):
        if end < start or not metrics:
            return
        expression = selector(metrics, labels) + f"[{end - start + 1}ms]"
        try:
            yield from self.vector(expression, end)
        except PrometheusError as error:
            if end - start < 1000 or "too many samples" not in str(error):
                raise
            middle = (start + end) // 2
            yield from self.matrix(metrics, labels, start, middle)
            yield from self.matrix(metrics, labels, middle + 1, end)

    def windows(self, metrics, labels, start, end, width=HOUR):
        for since in range(start, end + 1, width):
            yield list(self.rows(metrics, labels, since, min(since + width - 1, end)))
