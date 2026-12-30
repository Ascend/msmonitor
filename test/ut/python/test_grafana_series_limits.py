# Copyright (c) 2026 Huawei Technologies Co.,Ltd.
# MindStudio is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

import re
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

with patch.object(sys, "path", [str(Path(__file__).resolve().parents[3] / "deploy/center"), *sys.path]):
    from query import QueryService
    from query.l2 import RANGE_SUM, STEP
    from query.operator_ranks import batch_samples
    from query.operator_trends import OP_STEP, OP_TOTAL
    from query.prometheus import Prometheus, PrometheusError
    from query.summary import Summary


class SeriesLimitTest(unittest.TestCase):
    def setUp(self):
        self.prom = Prometheus()
        self.limit = PrometheusError("vmstorage: the number of matching timeseries exceeds 1000000")

    def test_rank_splits_preserve_scope_short_ranks_and_leading_zeros(self):
        streams = ["0", "01", "1", "10", "12", "999"]

        def request(path, params):
            self.assertEqual(path, "label/rank/values")
            self.assertEqual((params["start"], params["end"]), (0.01, 0.05))
            query = params["match[]"]
            self.assertIn(f'__name__="{OP_STEP}"', query)
            self.assertIn('job_name="run",operator_kind="Kernel"', query)
            if 'rank!~"[0-9]+"' in query:
                return []
            pattern = re.search('rank=~"([^"]+)"', query)
            if pattern and pattern[1].endswith(".*"):
                self.assertIn('rank!~".*[^0-9].*"', query)
            ranks = [r for r in streams if not pattern or re.fullmatch(pattern[1], r)]
            if len(ranks) > 2:
                raise self.limit
            return ranks

        self.prom.request = request
        filters = {"job_name": "run", "operator_kind": "Kernel"}
        self.assertCountEqual(self.prom.labels(OP_STEP, "rank", filters, 10, 50), streams)
        self.assertNotIn("rank=~", filters)

    def test_index_values_are_merged_without_losing_heartbeats_or_aggregate_ranks(self):
        for metric, name in ((RANGE_SUM, "range_name"), ((STEP, "msmonitor_process_heartbeat"), "job_name")):
            self.prom.request = Mock(side_effect=[self.limit, ["b"], ["b", "c"], *([[]] * 8), ["a"]])
            self.assertCountEqual(self.prom.labels(metric, name, {}, 0, 100), ["a", "b", "c"])
            self.assertIn('rank!~"[0-9]+"', self.prom.request.call_args_list[-1].args[1]["match[]"])

    def test_numeric_operator_lookup_deduplicates_types_and_excludes_other_ranks(self):
        filters = {"rank=~": "[0-9]+"}
        for reason in (self.limit, PrometheusError("context deadline exceeded")):
            self.prom.request = Mock(side_effect=[reason, ["A"], ["A", "B"], *([[]] * 8)])
            self.assertCountEqual(self.prom.labels(OP_TOTAL, "operator_type", filters, 0, 100), ["A", "B"])
            self.assertEqual(self.prom.request.call_count, 11)

    def test_retry_only_the_timed_out_label_partition_once(self):
        timeout = PrometheusError("context deadline exceeded")
        self.prom.request = Mock(side_effect=[self.limit, ["0"], timeout, ["1"], *([[]] * 9)])
        self.assertCountEqual(self.prom.labels(OP_STEP, "rank", {}, 10, 50), ["0", "1"])
        calls = self.prom.request.call_args_list
        self.assertEqual(calls[2], calls[3])
        self.assertEqual(len(calls), 13)
        self.prom.request = Mock(side_effect=[self.limit, timeout, timeout])
        with self.assertRaisesRegex(PrometheusError, "context deadline exceeded"):
            self.prom.labels(OP_STEP, "rank", {}, 10, 50)
        self.assertEqual(self.prom.request.call_count, 3)

    def test_unrestricted_jobs_timeout_splits_once_and_preserves_heartbeats(self):
        timeout = PrometheusError("context deadline exceeded")
        self.prom.request = Mock(side_effect=[timeout, ["train"], *([[]] * 9), ["heartbeat"]])
        self.assertEqual(Summary(self.prom).jobs(0, 100), ["heartbeat", "train"])
        calls = self.prom.request.call_args_list
        self.assertEqual(len(calls), 12)
        self.assertIn('rank=~"0.*"', calls[1].args[1]["match[]"])
        self.assertIn('rank!~"[0-9]+"', calls[-1].args[1]["match[]"])
        self.prom.request = Mock(side_effect=timeout)
        with self.assertRaises(PrometheusError):
            self.prom.labels(STEP, "rank", {"rank=~": "1|2"}, 0, 100)
        self.prom.request.assert_called_once()

    @patch("query.prometheus.MAX_PARTITION_REQUESTS", 5)
    def test_nested_partitions_and_retries_share_request_budget(self):
        timeout = PrometheusError("context deadline exceeded")
        self.prom.request = Mock(side_effect=[self.limit, self.limit, ["0"], timeout, ["00"]])
        with self.assertLogs(level="WARNING"), self.assertRaisesRegex(PrometheusError, "request"):
            self.prom.labels(OP_STEP, "rank", {}, 0, 100)
        self.assertEqual(self.prom.request.call_count, 5)
        self.prom.request = Mock(return_value=["1"])
        self.assertEqual(self.prom.labels(STEP, "rank", {}, 0, 100), ["1"])

    @patch("query.prometheus.PARTITION_SECONDS", 2)
    def test_deadline_limits_socket_timeout_and_stops_further_requests(self):
        with patch("query.prometheus.monotonic", return_value=10) as clock:

            def slow_request(*_args, **_kwargs):
                clock.return_value = 13
                raise self.limit

            self.prom.opener.open = Mock(side_effect=slow_request)
            with self.assertLogs(level="WARNING"), self.assertRaisesRegex(PrometheusError, "time"):
                self.prom.labels(STEP, "rank", {}, 0, 100)
            self.prom.opener.open.assert_called_once()
            self.assertEqual(self.prom.opener.open.call_args.kwargs["timeout"], 2)

    @patch("query.prometheus.MAX_PARTITION_REQUESTS", 2)
    def test_matrix_time_split_shares_budget(self):
        self.prom.vector = Mock(side_effect=[PrometheusError("too many samples"), []])
        with self.assertLogs(level="WARNING"), self.assertRaisesRegex(PrometheusError, "request"):
            list(self.prom.matrix([OP_STEP], {}, 0, 1999))
        self.assertEqual(self.prom.vector.call_count, 2)

    def test_failed_partition_and_restricted_matcher_propagate_errors(self):
        self.prom.request = Mock(side_effect=[self.limit, ["0"], PrometheusError("timeout")])
        with self.assertRaisesRegex(PrometheusError, "timeout"):
            self.prom.labels(OP_STEP, "rank", {}, 10, 50)
        for filters in ({"rank": "1"}, {"rank=~": "0*(1|2)"}, {"rank!=": "all"}):
            self.prom.request = Mock(side_effect=self.limit)
            with self.assertRaises(PrometheusError):
                self.prom.labels(STEP, "rank", filters, 0, 100)
            self.prom.request.assert_called_once()

    def test_matrix_time_split_retries_only_the_oversized_rank_partition(self):
        self.prom.vector = Mock(
            side_effect=[self.limit, ["first"], PrometheusError("too many samples"), ["left"], ["right"], *([[]] * 8)]
        )
        rows = self.prom.matrix(["msmonitor_comm_group_member"], {"rank=~": "[0-9]+"}, 0, 1999)
        self.assertEqual(list(rows), ["first", "left", "right"])
        for call in self.prom.vector.call_args_list[3:5]:
            self.assertIn('rank=~"1.*"', call.args[0])

    def test_indexed_operator_ranks_keep_exact_decimal_labels(self):
        prom = Mock()
        prom.labels.return_value = ["all", "002", "2", "3", "12", "2.x"]
        prom.rows.return_value = []
        with QueryService(summary=Summary(prom)) as service:
            service.operator_rank_options("run", 0, 100, 8, ranks="2-3")
        self.assertEqual(prom.rows.call_count, 2)
        for call in prom.rows.call_args_list:
            self.assertCountEqual(call.args[1]["rank=~"].split("|"), ["002", "2", "3"])

    def test_split_operator_batch_on_sample_or_window_limit(self):
        for end in (4999, 59999):
            for members in (None, {1: None, 2: [500, 1500]}):
                with self.subTest(end=end, members=members):
                    self.check_batch_split(end, members)

    def check_batch_split(self, end, members):
        ranks = ["001", "2"] if members is None else [1, 2]
        patterns = ['"001|2"', '"001"', '"2"'] if members is None else ['"0*(1|2)"', '"0*(1)"', '"0*(2)"']
        seen = []

        def request(path, params):
            query = params["query"]
            if path == "query_range" or end == 4999:
                self.assertIn("rank=~" + patterns[len(seen)], query)
                seen.append(path)
                if len(seen) == 1:
                    raise self.limit
            if path == "query_range":
                return {"result": [{"values": [[1, "1"]]}]}
            rank = "001" if len(seen) == 2 else "2"
            return {
                "result": [
                    {"metric": {"__name__": metric, "rank": rank, "operator_type": "A"}, "values": [[0.1, value]]}
                    for metric, value in ((OP_STEP, "8"), (OP_TOTAL, "0.25"))
                ]
            }

        self.prom.request = request
        actual = batch_samples(self.prom, {"job_name": "job"}, 0, end, 8, members, ranks)
        self.assertEqual(seen, ["query" if end == 4999 else "query_range"] * 3)
        expected = [(1, "A", 250.0)]
        if members is None:
            expected.append((2, "A", 250.0))
        self.assertEqual(actual, expected)

    def test_failed_late_window_does_not_duplicate_earlier_samples(self):
        self.prom.request = Mock(return_value={"result": [{"values": [[1, "1"], [2, "1"]]}]})
        label = {"rank": "1", "operator_type": "A"}
        rows = [(OP_STEP, label, 100, 8), (OP_TOTAL, label, 100, 0.25)]
        self.prom.rows = Mock(side_effect=[rows, self.limit, rows, [], [], []])
        self.assertEqual(batch_samples(self.prom, {}, 0, 59999, 8, None, ["1", "2"]), [(1, "A", 250.0)])

    def test_operator_batch_propagates_unrelated_and_single_rank_errors(self):
        for ranks, error in ((["1", "2"], PrometheusError("timeout")), (["1"], self.limit)):
            self.prom.request = Mock(side_effect=error)
            with self.assertRaises(PrometheusError) as caught:
                batch_samples(self.prom, {}, 0, 4999, 8, None, ranks)
            self.assertIs(caught.exception, error)
            self.prom.request.assert_called_once()
