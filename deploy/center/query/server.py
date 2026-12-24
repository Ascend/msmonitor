# Copyright (c) 2026 Huawei Technologies Co.,Ltd.
# MindStudio is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Loopback adapter for the Grafana proxy and trusted local clients."""

import json
import logging
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import BoundedSemaphore
from urllib.parse import parse_qs, urlsplit

from .prometheus import PrometheusError
from .service import QueryService


def dispatch(service, path, params):
    def arg(key, default=""):
        return params.get(key, [default])[0]

    def ranks_arg():
        # Grafana sends a text filter. Other HTTP clients can send a JSON array.
        ranks = arg("ranks")
        return json.loads(ranks) if ranks.lstrip().startswith("[") else ranks

    if path == "health":
        return {"ok": True}
    job = arg("job")
    if path == "recent":
        return service.recent(job)
    if path == "nodes":
        return service.nodes(job)

    start, end = arg("from"), arg("to")
    if path == "jobs":
        return service.jobs(start, end)
    window = job, start, end
    if path == "overview":
        return service.overview(*window)
    if path == "rank-trend":
        return service.rank_trend(*window, arg("rank"), all_steps=arg("all") == "true")
    if path == "groups":
        return service.groups(*window)
    if path == "rank-search":
        return service.rank_search(*window, q=arg("q"), limit=arg("limit", 20))

    selections = json.loads(arg("selections")) if arg("selections") else None
    if arg("selections") and selections is None:
        raise ValueError("selections 必须是非空列表")
    step = arg("step") or None
    if path in ("ranges", "coverage-duration"):
        query = service.ranges if path == "ranges" else service.coverage_duration
        return query(*window, ranks=ranks_arg(), selections=selections, progressive=arg("progressive") == "true")
    if path in ("coverage-ranks", "operator-ranks"):
        paging = {k: arg(k) for k in ("page", "page_size", "sort", "order") if k in params}
        if path == "coverage-ranks":
            return service.coverage_ranks(*window, step, ranks=ranks_arg(), selections=selections, **paging)
        return service.operator_ranks(
            *window, step, json.loads(arg("operators", "{}")), ranks=ranks_arg(), selections=selections, **paging
        )
    if path == "operator-rank-options":
        return service.operator_rank_options(*window, step, ranks=ranks_arg(), selections=selections)
    if path == "group-search":
        return service.group_search(
            *window,
            step,
            arg("list"),
            selections=selections,
            framework=arg("framework", None),
            q=arg("q"),
            limit=arg("limit", 20),
        )
    if path == "operator-trend-options":
        return service.operator_trend_options(*window, selections=selections)
    kind = arg("kind", "Kernel")
    if path == "operator-trends":
        return service.operator_trends(*window, json.loads(arg("operators", "[]")), kind=kind, selections=selections)
    if path == "kde-options":
        return service.kde_options(*window, step, arg("rank"), kind=kind)
    if path == "kde":
        return service.kde(*window, step, arg("rank"), arg("operator"), kind=kind)
    raise LookupError(path)


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        request = urlsplit(self.path)
        path = request.path.strip("/").removeprefix("summary/")
        try:
            with self.server.requests:
                result = dispatch(self.server.service, path, parse_qs(request.query, max_num_fields=128))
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
    address = ("127.0.0.1", int(os.environ.get("MSMONITOR_SUMMARY_PORT", "19103")))
    with QueryService() as service, ThreadingHTTPServer(address, Handler) as server:
        server.service = service
        server.requests = BoundedSemaphore(12)
        server.serve_forever()


if __name__ == "__main__":
    main()
