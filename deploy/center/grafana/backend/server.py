# Copyright (c) 2026 Huawei Technologies Co.,Ltd.
# MindStudio is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Loopback API behind the authenticated Grafana data-source proxy."""

import json
import logging
import os
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import BoundedSemaphore
from urllib.parse import parse_qs, urlsplit

from l2 import Selection
from l2_ranks import FIELDS as COVERAGE_FIELDS
from operator_ranks import rank_intervals, selected_operators
from operator_trends import OPERATOR_KINDS
from prometheus import Prometheus, PrometheusError
from summary import Summary


def setting_metric(name):
    value = os.environ.get(name, "")
    if value and not re.fullmatch(r"[a-zA-Z_:][a-zA-Z0-9_:]*", value):
        raise ValueError(f"{name} must name a Prometheus metric")
    return value


def milliseconds(text):
    value = int(text)
    if value < 0:
        raise ValueError("时间范围无效")
    return value


def rank_ids(text):
    values = {int(part) for part in re.split(r"[ ,，]+", text.strip()) if part}
    if any(value < 0 for value in values):
        raise ValueError("Rank 必须为非负整数")
    return values


def domain_selections(raw, allow_source=False):
    if not raw:
        return (Selection(),)
    items = json.loads(raw)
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


def rank_pagination(arg, sort_by_rank, default_size, max_size):
    order = arg("order", "asc" if sort_by_rank else "desc")
    size = int(arg("page_size", default_size))
    if order not in ("asc", "desc") or not 1 <= size <= max_size:
        raise ValueError("Rank 表的排序或分页参数无效")
    return order == "desc", int(arg("page", "1")), size


def operator_rank_request(summary, path, arg, scope, start, end, history):
    step = milliseconds(arg("step"))
    views = domain_selections(arg("selections"))
    if len(views) != 1:
        raise ValueError("请选择一个框架域或分组")
    view = views[0]
    if path == "group-search":
        mode, limit = arg("list"), int(arg("limit", "20"))
        if mode not in ("frameworks", "groups", "ranks") or not 1 <= limit <= 64:
            raise ValueError("分组搜索类型或数量无效")
        return summary.operator_ranks.search(
            scope, start, end, step, mode, view, arg("framework", None), arg("q").strip(), limit, history
        )
    ranges = rank_intervals(arg("ranks"))
    if path == "operator-rank-options":
        return summary.operator_ranks.options(scope, start, end, step, view, ranges, history)
    ops = selected_operators(arg("operators", "{}"))
    field = arg("sort", "rank")
    sort = None if field == "rank" else tuple(field.split(":", 1))
    if sort is not None and sort not in ops:
        raise ValueError("Rank 算子排序字段无效")
    descending, page, size = rank_pagination(arg, sort is None, default_size=32, max_size=64)
    return summary.operator_ranks.query(
        scope,
        start,
        end,
        step,
        view,
        ranges,
        ops,
        sort,
        descending,
        page,
        size,
        history,
    )


def dispatch(summary, path, params):
    def arg(key, default=""):
        return params.get(key, [default])[0]

    if path == "health":
        return {"ok": True}

    scope = {"job_name": arg("job")}
    if not scope["job_name"]:
        raise ValueError("请选择 job_name")
    if path == "recent":
        return summary.recent(scope)
    if path == "nodes":
        return summary.nodes(scope)

    start, end = milliseconds(arg("from")), milliseconds(arg("to"))
    if start > end:
        raise ValueError("时间范围无效")

    def history():
        return summary.group_history(scope, start, end)

    if path == "overview":
        return summary.overview_result(scope, start, end)
    if path == "rank-trend":
        rank = milliseconds(arg("rank"))
        return {"rows": summary.rank_trend(scope, start, end, rank, arg("all") == "true")}
    if path == "groups":
        return {"groups": summary.group_list(scope, start, end)}
    if path == "coverage-ranks":
        views = domain_selections(arg("selections"))
        step = milliseconds(arg("step")) if arg("step") else None
        sort = arg("sort", "uncovered_communication")
        if sort not in (*COVERAGE_FIELDS, "rank"):
            raise ValueError("Rank 表的排序或分页参数无效")
        descending, page, size = rank_pagination(arg, sort == "rank", default_size=64, max_size=200)
        return summary.coverage_ranks.query(
            scope,
            start,
            end,
            step,
            rank_ids(arg("ranks")),
            views,
            history,
            sort,
            descending,
            page,
            size,
        )
    if path in {"ranges", "coverage-duration"}:
        return summary.l2(
            scope,
            start,
            end,
            path,
            rank_ids(arg("ranks")),
            domain_selections(arg("selections"), allow_source=path == "ranges"),
            progressive=arg("progressive") == "true",
        )
    if path in {"operator-ranks", "operator-rank-options", "group-search"}:
        return operator_rank_request(summary, path, arg, scope, start, end, history)
    if path == "rank-search":
        limit = int(arg("limit", "20"))
        if not 1 <= limit <= 100:
            raise ValueError("Rank 搜索数量必须在 1 到 100 之间")
        return summary.search_ranks(scope, start, end, arg("q").strip(), limit)
    if path == "operator-trend-options":
        return summary.domain_trends.query(scope, start, end, domain_selections(arg("selections")), history)
    if path in {"operator-trends", "kde-options", "kde"}:
        kind = arg("kind", "Kernel")
        if kind not in OPERATOR_KINDS:
            raise ValueError("算子类别无效")
        if path == "operator-trends":
            names = json.loads(arg("operators", "[]"))
            if not isinstance(names, list) or not names or not all(isinstance(name, str) and name for name in names):
                raise ValueError("请选择算子类型")
            return summary.domain_trends.query(
                scope,
                start,
                end,
                domain_selections(arg("selections")),
                history,
                kind,
                tuple(dict.fromkeys(names)),
            )
        step = milliseconds(arg("step"))
        rank = arg("rank")
        if not rank.isascii() or not rank.isdecimal():
            raise ValueError("Rank 必须为非负整数")
        if path == "kde-options":
            return summary.kde_options(scope, start, end, step, kind, rank)
        return {"profiles": summary.kde(scope, start, end, step, kind, rank, arg("operator"))}
    raise LookupError(path)


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        request = urlsplit(self.path)
        path = request.path.strip("/").removeprefix("summary/")
        try:
            with self.server.requests:
                result = dispatch(self.server.summary, path, parse_qs(request.query, max_num_fields=128))
            self.respond(200, result)
        except ValueError as error:
            self.respond(400, {"message": str(error)})
        except LookupError:
            self.respond(404, {"message": "查询不存在"})
        except PrometheusError as error:
            self.respond(502, {"message": str(error)})
        except Exception:
            logging.exception("Step query failed at %s", path)
            self.respond(500, {"message": "Step 查询失败，请查看服务日志"})

    def respond(self, code, result):
        body = json.dumps(result, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    # Preserve the BaseHTTPRequestHandler keyword parameter name.
    def log_message(self, format, *args):  # pylint: disable=redefined-builtin
        if len(args) > 1 and str(args[1]).startswith(("4", "5")):
            logging.warning("%s %s", urlsplit(self.path).path, args[1])


def main():
    wait = os.environ.get("MSMONITOR_REPORT_WAIT_SECONDS", "")
    if wait and (not wait.isdecimal()):
        raise ValueError("MSMONITOR_REPORT_WAIT_SECONDS must be a nonnegative integer")
    summary = Summary(
        Prometheus(),
        setting_metric("MSMONITOR_EXPECTED_RANKS_METRIC"),
        setting_metric("MSMONITOR_RECEIVED_TIMESTAMP_METRIC"),
        setting_metric("MSMONITOR_RUN_STATUS_METRIC"),
        int(wait) if wait else None,
    )
    with ThreadingHTTPServer(("127.0.0.1", int(os.environ.get("MSMONITOR_SUMMARY_PORT", "19103"))), Handler) as server:
        server.summary = summary
        server.requests = BoundedSemaphore(12)
        server.serve_forever()


if __name__ == "__main__":
    main()
