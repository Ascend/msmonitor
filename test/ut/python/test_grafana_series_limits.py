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
        for errors in ([timeout], [self.limit, timeout, timeout]):
            self.prom.request = Mock(side_effect=errors)
            with self.assertRaisesRegex(PrometheusError, "context deadline exceeded"):
                self.prom.labels(OP_STEP, "rank", {}, 10, 50)
            self.assertEqual(self.prom.request.call_count, len(errors))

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
