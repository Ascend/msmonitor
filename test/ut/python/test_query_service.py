# Copyright (c) 2026 Huawei Technologies Co.,Ltd.
# MindStudio is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

with patch.object(sys, "path", [str(Path(__file__).resolve().parents[3] / "deploy/center"), *sys.path]):
    from query import QueryService
    from query.l2 import COVERAGE, DURATION, STEP
    from query.operator_trends import OP_STEP, OP_TOTAL
    from query.prometheus import Prometheus
    from query.server import dispatch as dispatch_request
    from query.summary import Summary


def batch_ranks(matchers):
    return {int(x) for x in matchers["rank=~"].removeprefix("0*(").removesuffix(")").split("|")}


class QueryServiceTest(unittest.TestCase):
    def test_invalid_selection_is_not_an_all_rank_query(self):
        prom = Mock()
        params = {"job": ["train"], "from": ["0"], "to": ["1"], "selections": ["null"]}
        with QueryService(summary=Summary(prom)) as service, self.assertRaises(ValueError):
            dispatch_request(service, "ranges", params)
        self.assertFalse(prom.mock_calls)

    def test_trend_merges_unequal_batches_after_stream_retries(self):
        prom = Mock()
        prom.labels.return_value = [str(rank) for rank in range(1025)]

        def windows(metrics, filters, *_, **kwargs):
            batch = batch_ranks(filters)
            for stamp in (10, 20):
                rows = []
                for rank in (0, 1, 1024):
                    if rank not in batch:
                        continue
                    label = {"rank": str(rank), "operator_type": "MatMul", "stream": "0"}
                    rows.extend([(OP_STEP, label, stamp, 8), (OP_TOTAL, label, stamp, rank + stamp)])
                yield rows

        prom.windows.side_effect = windows
        with QueryService(summary=Summary(prom)) as service:
            result = service.operator_trends("train", 0, 100, ["MatMul"])
            params = {"job": ["train"], "from": ["0"], "to": ["100"], "operators": ['["MatMul"]']}
            self.assertEqual(dispatch_request(service, "operator-trends", params), result)
        self.assertEqual(prom.windows.call_count, 2)
        stat = result["rows"][0]["series"][0]["MatMul"]
        self.assertEqual(stat, {"min": 20000, "max": 1044000, "value": 1085000 / 3, "ranks": 3, "count": 3})

    def test_native_and_http_overview_share_work(self):
        prom = Mock()
        prom.labels.return_value = ["0", "1"]
        prom.windows.return_value = []
        prom.matrix.return_value = [
            {"metric": {"rank": rank, "__name__": metric}, "values": [(0.1, value)]}
            for rank, duration in [("0", 1), ("1", 3)]
            for metric, value in [(STEP, 8), (DURATION, duration)]
        ]
        with QueryService(summary=Summary(prom)) as service:
            result = service.overview(job="train", start=0, end=120)
            params = {"job": ["train"], "from": ["0"], "to": ["120"]}
            self.assertEqual(dispatch_request(service, "overview", params), result)
            self.assertEqual(result["rows"][0]["mean"], 2000)
            prom.matrix.assert_called_once()
            with self.assertRaises(ValueError):
                service.overview("train", 10, 9)
            with self.assertRaises(ValueError):
                service.coverage_ranks("train", 0, 1, page_size=201)

    def test_discovery_matches_dashboard_labels(self):
        prom = Prometheus()
        prom.request = Mock()
        prom.request.return_value = ["job-b", "", "job-a"]
        with QueryService(summary=Summary(prom)) as service:
            self.assertEqual(service.jobs(1000, 2500), {"jobs": ["job-a", "job-b"]})
            prom.request.assert_called_once_with(
                "label/job_name/values",
                {
                    "match[]": '{__name__=~"msmonitor_step_index|msmonitor_process_heartbeat"}',
                    "start": 1.0,
                    "end": 2.5,
                },
            )

    def test_large_rank_options_verify_rare_types_and_stop_when_exhausted(self):
        prom = Mock()
        calls = []

        def labels(metric, name, filters, *_):
            if filters["operator_kind"] == "Communication":
                return []
            if name == "rank":
                return [str(rank) for rank in range(10240)]
            self.assertEqual(name, "operator_type")
            return [] if "Rare" in filters["operator_type!~"] else ["Rare", "Unpaired"]

        def samples(metrics, filters, *_):
            batch = batch_ranks(filters)
            calls.append(batch)
            if 0 in batch:
                op = {"rank": "0", "operator_type": "A.B"}
                return [(OP_STEP, op, 50, 8), (OP_TOTAL, op, 50, 2)]
            self.assertEqual(filters["operator_type!~"], r"A\.B")
            if 2100 in batch:
                rare = {"rank": "2100", "operator_type": "Rare"}
                unpaired = {"rank": "2100", "operator_type": "Unpaired"}
                return [
                    (OP_STEP, rare, 50, 8),
                    (OP_TOTAL, rare, 50, 0),
                    (OP_STEP, unpaired, 55, 8),
                    (OP_TOTAL, unpaired, 60, 1),
                ]
            return []

        prom.labels.side_effect = labels
        prom.rows.side_effect = samples
        service = QueryService(summary=Summary(prom))
        options = service.operator_rank_options("train", 0, 100, 8)
        self.assertEqual(options["operators"], {"Kernel": ["A.B", "Rare"], "Communication": []})
        self.assertIn(2100, calls[-1])
        self.assertLess(sum(map(len, calls)), 10240)

    def test_coverage_across_batches_and_missing_ranks(self):
        prom = Mock()
        prom.vector.return_value = [{"metric": {"rank": str(i)}} for i in range(10241)]

        def matrix(metrics, filters, *_):
            ranks = (0, 1023, 1024, 10240)
            if metrics == [STEP]:
                for rank in ranks:
                    yield {"metric": {"__name__": STEP, "rank": str(rank)}, "values": [(0.05, 9)]}
                return
            for rank in batch_ranks(filters):
                labels = {"rank": str(rank)}
                yield {"metric": {**labels, "__name__": DURATION}, "values": [(0.05, 1)]}
                yield {"metric": {**labels, "__name__": COVERAGE, "scope": "overlap"}, "values": [(0.05, rank / 10240)]}

        prom.matrix.side_effect = matrix
        service = QueryService(summary=Summary(prom))
        table = service.coverage_ranks("job", 0, 100, step=9, sort="overlap", page_size=5)
        self.assertEqual(table["total"], 10241)
        self.assertEqual([r["rank"] for r in table["rows"]], [10240, 1024, 1023, 0, 1])
        self.assertIsNone(table["rows"][-1]["values"]["overlap"])
        self.assertEqual(table["rows"][0]["values"]["overlap"], 1000)
        params = {
            "job": ["job"],
            "from": ["0"],
            "to": ["100"],
            "step": ["9"],
            "sort": ["overlap"],
            "page_size": ["5"],
            "page": ["2"],
        }
        next_page = dispatch_request(service, "coverage-ranks", params)
        self.assertEqual(next_page["rows"][0]["rank"], 2)
        prom.vector.assert_called_once()
