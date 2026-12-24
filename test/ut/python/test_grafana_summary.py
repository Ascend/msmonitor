# Copyright (c) 2026 Huawei Technologies Co.,Ltd.
# MindStudio is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

import json
import sys
import unittest
from concurrent.futures import Executor, Future, ThreadPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from functools import partial
from itertools import count
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch

with patch.object(sys, "path", [str(Path(__file__).resolve().parents[3] / "deploy/center"), *sys.path]):
    from query.l2 import COVERAGE, RANGE_CALLS, RANGE_SUM, Selection
    from query.operator_trends import OP_STEP, OP_TOTAL
    from query.prometheus import DAY, Prometheus
    from query import QueryService
    from query.server import dispatch as dispatch_request
    from query.summary import (
        DURATION,
        STEP,
        VALID,
        Summary,
        add_rank,
        durations,
        fresh_bucket,
        newer,
        step_keys,
        summarize_reporting,
    )


def dispatch(summary, path, params):
    return dispatch_request(QueryService(summary=summary), path, params)


class StepStatisticsTest(unittest.TestCase):
    def test_topology_combines_asynchronous_rank_snapshots(self):
        class Prom:
            def rows(self, *_args):
                for stamp, rank, group in [(10, "0", "a"), (12, "1", "a"), (20, "0", "b")]:
                    yield "", {"rank": rank, "comm_group": group, "group_name": "tp"}, stamp, 1

        summary = Summary(Prom())
        self.assertEqual(summary.group_list({}, 0, 15), [{"id": "a", "type": "tp", "ranks": [0, 1]}])
        self.assertEqual(
            summary.group_list({}, 0, 25),
            [{"id": "a", "type": "tp", "ranks": [1]}, {"id": "b", "type": "tp", "ranks": [0]}],
        )

    def test_group_list_preserves_framework_names_and_members(self):
        prom = Mock()
        prom.rows.return_value = [
            ("", {"rank": rank, "comm_group": group, "group_name": name}, 10, 1)
            for rank, group, name in [
                ("3", "a", ""),
                ("1", "a", "ExpertDP"),
                ("3", "b", "expertdp"),
                ("0", "c", "ExpertDP"),
                ("2", "c", "ExpertDP"),
                ("0", "d", ""),
            ]
        ]
        groups = Summary(prom).group_list({}, 0, 15)
        self.assertEqual(
            groups,
            [
                {"id": "a", "type": "ExpertDP", "ranks": [1, 3]},
                {"id": "b", "type": "expertdp", "ranks": [3]},
                {"id": "c", "type": "ExpertDP", "ranks": [0, 2]},
                {"id": "d", "type": "", "ranks": [0]},
            ],
        )

    def test_duplicate_and_all_are_excluded_from_rank_count(self):
        rows = (
            [
                (STEP, {"rank": rank}, stamp, 12.0)
                for rank, stamp in (("0", 1), ("0", 2), ("1", 1), ("2", 1), ("all", 1))
            ]
            + [
                (DURATION, {"rank": rank}, stamp, value)
                for rank, stamp, value in (
                    ("0", 1, 0.09),
                    ("0", 2, 0.10),
                    ("1", 1, 0.14),
                    ("2", 1, 0.8),
                    ("all", 1, 10.0),
                )
            ]
            + [(VALID, {"rank": "2"}, 1, 0.0)]
        )
        latest = {}
        for _, rank, stamp, duration in durations(rows, step_keys(rows)):
            newer(latest, rank, stamp, duration)
        bucket = {**fresh_bucket(), "step": 12}
        for rank, (_, duration) in latest.items():
            add_rank(bucket, rank, duration)
        result = summarize_reporting(bucket, 2, 1, 30, 40)
        self.assertEqual((result["count"], result["mean"], result["spread"]), (2, 120, 40))

    def test_one_missing_among_one_hundred_thousand(self):
        bucket = {**fresh_bucket(), "step": 12}
        for rank in range(99_999):
            add_rank(bucket, rank, 100)
        pending = summarize_reporting(bucket, 100_000, 10, 30, 39)
        self.assertEqual((pending["status"], pending["missing"]), ("上报中", None))
        self.assertEqual(summarize_reporting(bucket, 100_000, 10, 30, 40)["missing"], 1)
        add_rank(bucket, 99_999, 100)
        self.assertEqual(summarize_reporting(bucket, 100_000, 10, 30, 45)["missing"], 0)

    def test_spread_requires_two_valid_ranks(self):
        bucket = {**fresh_bucket(), "step": 12}
        self.assertIsNone(summarize_reporting(bucket, None, None, None, 0)["mean"])
        add_rank(bucket, 7, 120)
        self.assertIsNone(summarize_reporting(bucket, None, None, None, 0)["spread"])


class L2AggregationTest(unittest.TestCase):
    def summarize(self, mode, name, rows):
        prom = Mock()
        prom.labels.side_effect = lambda metric, *args: ["0", "1", "2"] if metric == STEP else [name]
        steps = [(STEP, {"rank": str(rank)}, 10, 1.0) for rank in range(3)]
        prom.matrix.return_value = [
            {"metric": {"__name__": metric, **labels}, "values": [(stamp / 1000, str(value))]}
            for metric, labels, stamp, value in steps + rows
        ]
        result = Summary(prom).l2({}, 0, 20, mode, set(), (Selection(),))
        self.assertEqual(result["unit"], "ms")
        return result["rows"][0]["series"][0][name]

    def test_broken_worker_pool_is_replaced_after_submit_or_result_failure(self):
        completed = Future()
        completed.set_result(({}, {1: (2, 3)}))
        failed = Future()
        failed.set_exception(BrokenProcessPool())
        args = {}, 0, DAY, "coverage-duration", range(32), False, {}, set(), [(0, "", None)], {""}

        for stage in ("submit", "result"):
            with self.subTest(stage=stage):
                broken, replacement = Mock(), Mock()
                for pool in (broken, replacement):
                    pool.map.side_effect = partial(Executor.map, pool)
                broken.submit.side_effect = [completed, BrokenProcessPool() if stage == "submit" else failed]
                replacement.submit.return_value = completed
                queries = Summary(Prometheus()).l2_queries
                with (
                    patch("query.execution.worker_count", return_value=2),
                    patch("query.execution.ProcessPoolExecutor", side_effect=[broken, replacement]) as factory,
                ):
                    with self.assertRaises(BrokenProcessPool):
                        queries.block(*args)
                    broken.shutdown.assert_called_once_with(wait=False, cancel_futures=True)
                    self.assertEqual(queries.block(*args), ({}, {1: (2, 3)}))
                    self.assertEqual(factory.call_count, 2)
                    self.assertEqual(replacement.submit.call_count, 2)

    def test_range_extrema_use_rank_means_and_mean_uses_call_weights(self):
        rows = []
        for rank, source, seconds, calls in [
            (0, "Host", 0, 1),
            (0, "Device", 0.006, 2),
            (1, "Host", 0.010, 1),
            (2, "Host", 0, 0),
        ]:
            labels = {"rank": str(rank), "range_name": "load", "source": source}
            rows.extend([(RANGE_SUM, labels, 10, seconds), (RANGE_CALLS, labels, 10, calls)])
        self.assertEqual(
            self.summarize("ranges", "load", rows), {"value": 4, "min": 2, "max": 10, "count": 4, "ranks": 2}
        )

    def test_activity_duration_scales_each_device_before_aggregating_ranks(self):
        rows = [
            (DURATION, {"rank": "0"}, 10, 8),
            (DURATION, {"rank": "1"}, 10, 2),
            (COVERAGE, {"rank": "0", "scope": "overlap", "device": "0"}, 10, 0.25),
            (COVERAGE, {"rank": "0", "scope": "overlap", "device": "1"}, 10, 0.5),
            (COVERAGE, {"rank": "1", "scope": "overlap", "device": "0"}, 10, 0),
            (COVERAGE, {"rank": "2", "scope": "overlap", "device": "0"}, 10, 0.75),
        ]
        self.assertEqual(
            self.summarize("coverage-duration", "overlap", rows),
            {"value": 1500, "min": 0, "max": 3000, "count": 2, "ranks": 2},
        )

    def test_activity_duration_requires_a_finite_duration_at_the_same_rank_and_timestamp(self):
        rows = [
            (DURATION, {"rank": "0"}, 10, 2),
            (DURATION, {"rank": "1"}, 11, 6),
            (DURATION, {"rank": "2"}, 10, float("nan")),
            (COVERAGE, {"rank": "0", "scope": "kernel_active"}, 10, 0.5),
            (COVERAGE, {"rank": "1", "scope": "kernel_active"}, 10, 0.25),
            (COVERAGE, {"rank": "2", "scope": "kernel_active"}, 10, 0.5),
        ]
        self.assertEqual(
            self.summarize("coverage-duration", "kernel_active", rows),
            {"value": 1000, "min": 1000, "max": 1000, "count": 1, "ranks": 1},
        )

    def test_paging_merges_retries_and_clips_the_leading_cached_tile(self):
        prom = Mock()
        prom.labels.return_value = ["0", "1"]
        # Step 2 straddles a cache boundary. Rank 0 retries its report in the next tile.
        points = {
            "0": [(100, 1, 1.0), (120, 1, 0.2), (299, 2, 0.5), (301, 2, 0.8)],
            "1": [(90, 1, 0.9), (298, 2, 0.2), (620, 3, 0.4)],
        }

        def matrix(metrics, filters, start, end):
            for rank, samples in points.items():
                for metric in metrics:
                    labels = {"__name__": metric, "rank": rank}
                    if metric == COVERAGE:
                        labels.update(scope="overlap", device="0")
                    values = [
                        (ts, step if metric == STEP else val) for ts, step, val in samples if start <= ts * 1000 <= end
                    ]
                    if metric == DURATION:
                        values = [(ts, 2 if rank == "0" else 1) for ts, _ in values]
                    yield {"metric": labels, "values": values}

        prom.matrix.side_effect = matrix
        prom.vector.return_value = [{"value": [650, "620"]}]
        summary = Summary(prom)
        args = {}, 110000, 650000, "coverage-duration", set(), (Selection(),)
        expected = summary.l2(*args)
        self.assertEqual([row["step"] for row in expected["rows"]], [1, 2, 3])
        rows = [row["series"][0]["overlap"] for row in expected["rows"]]
        self.assertEqual([r["ranks"] for r in rows], [1, 2, 1])
        self.assertEqual([r["value"] for r in rows], [400, 900, 400])
        self.assertEqual((rows[1]["min"], rows[1]["max"]), (200, 1600))
        summary = Summary(prom)
        with patch("query.l2.monotonic", side_effect=count(0, 0.3).__next__):
            page = summary.l2(*args, progressive=True)
            self.assertTrue(page["partial"])
            self.assertEqual(page["unit"], "ms")
            for _ in range(8):
                page = summary.l2(*args, progressive=True)
                if not page.get("partial"):
                    break
        self.assertEqual(page, expected)

    def test_group_uses_membership_at_sample_time_and_keeps_empty_steps(self):
        prom = Mock()
        summary = Summary(prom)
        summary.group_history = Mock(return_value={0: {10: {"a": "tp"}, 30: {"b": "tp"}}})
        prom.vector.return_value = [{"metric": {"step_id": str(i)}} for i in range(3)]
        prom.matrix.return_value = [
            {"metric": {"__name__": STEP, "rank": "0"}, "values": [(0.02, 0), (0.04, 2)]},
            {"metric": {"__name__": COVERAGE, "scope": "overlap", "rank": "0"}, "values": [(0.02, 0.2), (0.04, 0.8)]},
            {"metric": {"__name__": DURATION, "rank": "0"}, "values": [(0.02, 2), (0.04, 3)]},
        ]
        result = summary.l2({}, 0, 50, "coverage-duration", set(), (Selection("group", "a"),))
        self.assertEqual([row["step"] for row in result["rows"]], [0, 1, 2])
        self.assertEqual(result["rows"][0]["series"][0]["overlap"]["value"], 400)
        self.assertEqual([row["series"] for row in result["rows"][1:]], [[{}], [{}]])
        self.assertEqual(prom.matrix.call_args.args[1]["rank=~"], "0*(0)")


class L2SelectionTest(unittest.TestCase):
    def setUp(self):
        self.prom = Mock()
        self.summary = Summary(self.prom)
        self.summary.group_history = Mock(
            return_value={
                0: {10: {"a": "dp"}},
                1: {10: {"a": "dp", "b": "dp", "c": "tp"}},
                2: {10: {"b": "dp"}},
                3: {10: {"c": "tp"}},
                4: {10: {"a": "dp"}},
                5: {10: {"c": "tp"}},
                6: {10: {"x": ""}},
            }
        )
        self.labels = [str(i) for i in range(7)]
        self.prom.labels.side_effect = lambda metric, *args: self.labels if metric == STEP else ["load"]

        def vector(query, end):
            if "tlast_over_time" in query:
                latest = max((ts, value) for metric, _, ts, value in self.points if metric == STEP)
                return [{"value": [end / 1000, str(latest[1])]}]
            if "count_values_over_time" in query:
                return [{"metric": {"step_id": str(s)}} for s in (7, 8)]
            return [{"metric": {"rank": r}} for r in self.labels]

        self.prom.vector.side_effect = vector
        self.points = []

        def matrix(metrics, filters, left, right):
            for metric, labels, ts, value in self.points:
                if metric in metrics and left <= ts <= right:
                    yield {"metric": {"__name__": metric, **labels}, "values": [(ts / 1000, value)]}

        self.prom.matrix.side_effect = matrix
        self.params = {"job": ["job"], "from": ["0"], "to": ["100"]}
        for r in self.labels:
            self.points.append((STEP, {"rank": r}, 8, 7))
            if r != "5":
                self.points.append((STEP, {"rank": r}, 15, 8))
        for r, ratio in [(0, 0), (1, 0.2), (2, 0.1), (3, 0.2), (6, 0.9)]:
            self.activity(r, 15, ratio)
        self.points.append((STEP, {"rank": "2"}, 20, 8))
        self.activity(2, 20, 0.6)

    def activity(self, rank, timestamp, ratio):
        labels = {"rank": str(rank)}
        self.points.extend(
            [
                (DURATION, labels, timestamp, 1),
                (COVERAGE, {**labels, "scope": "overlap", "device": "0"}, timestamp, ratio),
            ]
        )

    def request(self, endpoint, selections, **params):
        query = {**self.params, "selections": [json.dumps(selections)]}
        query.update({key: [str(value)] for key, value in params.items()})
        return dispatch(self.summary, endpoint, query)

    def test_framework_union_group_and_source_share_one_sample_fetch(self):
        for r, host, device in [(0, 10, 1), (1, 20, 2), (2, 30, 3)]:
            for source, value in (("Host", host), ("Device", device)):
                labels = {"rank": str(r), "source": source, "domain": "default", "range_name": "load"}
                self.points.extend([(RANGE_SUM, labels, 15, value / 1000), (RANGE_CALLS, labels, 15, 1)])
        result = self.request("ranges", [{"framework": "dp", "source": "Host"}, {"group": "b", "source": "Device"}, {}])
        series = next(row["series"] for row in result["rows"] if row["step"] == 8)
        self.assertEqual(result["unit"], "ms")
        self.assertEqual([(v["load"]["value"], v["load"]["ranks"]) for v in series], [(20, 3), (2.5, 2), (11, 3)])
        self.prom.matrix.assert_called_once()

    def test_table_and_selected_trends_agree_and_keep_missing_step_ranks(self):
        views = [{"framework": "dp"}, {"group": "c"}]
        result = self.request("coverage-duration", views)
        series = next(row["series"] for row in result["rows"] if row["step"] == 8)
        self.assertEqual(
            [(v["overlap"]["ranks"], v["overlap"]["min"], v["overlap"]["max"]) for v in series],
            [(3, 0, 600), (2, 200, 200)],
        )
        self.prom.matrix.reset_mock()
        first = self.request("coverage-ranks", views, sort="overlap", order="desc", page_size=2)
        self.assertEqual((first["step"], first["unit"], first["total"]), (8, "ms", 6))
        self.assertEqual([(r["rank"], r["values"]["overlap"]) for r in first["rows"]], [(2, 600), (1, 200)])
        self.assertEqual(self.prom.matrix.call_count, 2)  # one step-index plus one activity batch, for all views/ranks
        second = self.request("coverage-ranks", views, sort="overlap", order="desc", page_size=2, page=2)
        self.assertEqual([(r["rank"], r["values"]["overlap"]) for r in second["rows"]], [(3, 200), (0, 0)])
        missing = self.request("coverage-ranks", views, sort="overlap", order="asc", page_size=2, page=7)
        self.assertEqual([r["rank"] for r in missing["rows"]], [4, 5])
        self.assertTrue(all(v is None for r in missing["rows"] for v in r["values"].values()))
        self.assertEqual(missing["page"], 3)
        asc = self.request("coverage-ranks", views, sort="overlap", order="asc", page_size=3)
        self.assertEqual([r["rank"] for r in asc["rows"]], [0, 1, 3])
        self.assertEqual(self.prom.matrix.call_count, 2)

    def test_unnamed_members_changed_membership_and_explicit_missing_step(self):
        self.summary.group_history.return_value[0] = {10: {"a": "dp"}, 14: {"c": "tp"}}
        table = self.request("coverage-ranks", [{"framework": "dp"}], step=8)
        self.assertEqual([r["rank"] for r in table["rows"]], [1, 2, 4])
        unnamed = self.request("coverage-ranks", [{"framework": ""}], step=7)
        self.assertEqual(unnamed["step"], 7)
        self.assertEqual([r["rank"] for r in unnamed["rows"]], [6])
        empty = self.request("coverage-ranks", [{}], step=99, ranks="1,6")
        self.assertEqual(empty["total"], 2)
        self.assertTrue(all(v is None for row in empty["rows"] for v in row["values"].values()))

    def test_latest_step_follows_report_time_after_numbering_restarts(self):
        self.points.append((STEP, {"rank": "0"}, 80, 1))
        self.assertEqual(self.request("coverage-ranks", [{}])["step"], 1)
        self.assertEqual(self.request("coverage-ranks", [{}], step=8)["step"], 8)

    def test_sparse_late_retry_only_reads_matching_buckets(self):
        self.params["to"] = ["600000"]
        self.points.extend([(STEP, {"rank": "2"}, 250000, 8)])
        self.activity(2, 250000, 0.8)

        def bucket_query(path, params):
            self.assertEqual(path, "query_range")
            self.assertIn("count_eq_over_time", params["query"])
            width = round(params["step"] * 1000)
            ends = sorted({((ts + width - 1) // width) * width for ts in (15, 20, 250000)})
            return {"result": [{"values": [(ts / 1000, 1) for ts in ends]}]}

        self.prom.request.side_effect = bucket_query
        result = self.request("coverage-ranks", [{}], step=8, sort="overlap", order="desc")
        self.assertEqual(result["rows"][1]["values"]["overlap"], 800)
        self.assertEqual(self.prom.matrix.call_count, 4)
        self.assertTrue(all(call.args[-1] - call.args[-2] <= 2400 for call in self.prom.matrix.call_args_list))


class OverviewTest(unittest.TestCase):
    @staticmethod
    def prom(samples):
        prom = Mock()
        prom.labels.return_value = ["0", "1"]
        prom.windows.return_value = []

        def matrix(metrics, labels, start, end):
            columns = {}
            for rank, stamp, step, duration, valid in samples:
                if start <= stamp <= end:
                    for name, value in ((STEP, step), (DURATION, duration), (VALID, valid)):
                        if value is not None:
                            columns.setdefault((str(rank), name), []).append((stamp / 1000, str(value)))
            return [
                {"metric": {"rank": rank, "__name__": name}, "values": values}
                for (rank, name), values in columns.items()
            ]

        prom.matrix.side_effect = matrix
        return prom

    def test_retry_invalidates_old_value_and_missing_flag_is_allowed(self):
        prom = self.prom(
            [
                (0, 100, 1, 3, 1),
                (0, 200, 1, 4, 0),
                (1, 100, 1, 2, None),
                (1, 200, 2, None, 1),
                (0, 300, 3, 2, 1),
                (1, 300, 3, 2, 1),
            ]
        )
        rows = Summary(prom).overview_result({}, 0, 400)["rows"]
        self.assertEqual([r["count"] for r in rows], [1, 0, 2])
        self.assertEqual(rows[0]["mean"], 2000)
        self.assertEqual((rows[2]["fast"]["rank"], rows[2]["slow"]["rank"]), (0, 0))

    def test_retry_across_hours_and_unaligned_duration(self):
        prom = self.prom(
            [
                (0, 100, 1, 3, 1),
                (0, 3_600_100, 1, 4, 0),
                (1, 101, 1, None, 1),
                (1, 102, None, 5, None),
            ]
        )
        row = Summary(prom).overview_result({}, 0, 3_601_000)["rows"][0]
        self.assertEqual(row["count"], 0)
        self.assertIsNone(row["mean"])

    def test_custom_receipt_and_expected_counts(self):
        prom = self.prom([])
        prom.matrix.side_effect = None
        prom.matrix.return_value = [
            {"metric": {"rank": "0", "__name__": name}, "values": [(0.1, str(value))]}
            for name, value in ((STEP, 1), (DURATION, 2), ("receipt", 1))
        ]
        prom.windows.return_value = [[("expected", {"step": "1"}, 100, 2.0)]]
        summary = Summary(prom, expected_metric="expected", received_metric="receipt", wait_seconds=10)
        row = summary.overview_result({}, 0, 300_000)["rows"][0]
        self.assertEqual((row["mean"], row["missing"], row["status"]), (2000, 1, "缺报"))

    def test_concurrent_panels_share_one_scan_across_clock_boundary(self):
        summary = Summary(self.prom([(0, 100, 1, 2, 1)]))
        started, waiting, release = Event(), Event(), Event()
        load = summary._rank_buckets

        class SharedFuture(Future):
            def result(self, timeout=None):
                waiting.set()
                return super().result(timeout)

        def paused(*args):
            started.set()
            self.assertTrue(release.wait(5))
            return load(*args)

        with (
            patch.object(summary, "_rank_buckets", side_effect=paused) as scan,
            patch("query.summary.time", return_value=101) as clock,
            patch("query.execution.Future", SharedFuture),
            ThreadPoolExecutor(2) as pool,
        ):
            overview = pool.submit(summary.overview_result, {}, 0, 200)
            self.assertTrue(started.wait(5))
            clock.return_value = 115
            trend = pool.submit(summary.rank_trend, {}, 0, 200, 0)
            self.assertTrue(waiting.wait(5))
            release.set()
            self.assertEqual(overview.result()["rows"][0]["mean"], trend.result()[0]["mean"])
            scan.assert_called_once()

    @patch("query.summary.time", return_value=330)
    def test_rolling_replays_late_ranks_and_expires_old_prefix(self, _):
        samples = [(0, 10_000, 1, 1, 1), (0, 50_000, 2, 2, 1), (0, 290_000, 3, 2, 1)]
        prom = self.prom(samples)
        summary = Summary(prom)
        with patch("query.summary.monotonic", return_value=1) as now:
            first = summary.overview_result({}, 0, 300_000)
            samples.extend([(1, 290_000, 3, 4, 1), (1, 310_000, 4, 3, 1)])
            result = summary.overview_result({}, 30_000, 330_000)
            self.assertEqual(prom.matrix.call_args.args[2:], (240_000, 330_000))
            self.assertEqual(result, Summary(self.prom(samples)).overview_result({}, 30_000, 330_000))
            self.assertEqual(first["rows"][-1]["count"], 1)
            samples.append((1, 50_000, 2, 4, 1))
            now.return_value = 122
            corrected = summary.overview_result({}, 40_000, 340_000)
            self.assertEqual(prom.matrix.call_args.args[2:], (40_000, 340_000))
            self.assertEqual(corrected["rows"][0]["count"], 2)

    @patch("query.summary.time", return_value=330)
    def test_partial_left_edge_and_retried_prefix_recompute(self, _):
        for stamp in (25_000, 50_000):
            samples = [(0, stamp, 1, 1, 1), (1, 55_000, 1, 2, 1), (0, 200_000, 2, 2, 1)]
            summary = Summary(self.prom(samples))
            summary.overview_result({}, 0, 300_000)
            samples.append((0, 320_000, 1, 5, 1))
            self.assertEqual(
                summary.overview_result({}, 30_000, 330_000),
                Summary(self.prom(samples)).overview_result({}, 30_000, 330_000),
            )


class JobStatusTest(unittest.TestCase):
    def test_overview_merges_nodes_and_uses_latest_rank_snapshot(self):
        prom = Mock()
        prom.labels.return_value = ["0", "1"]
        samples = []
        for rank, stamp, duration in (("0", 100, 2), ("1", 110, 6), ("0", 120, 4)):
            labels = {"job_name": "train", "rank": rank}
            samples.extend([(STEP, labels, stamp, 4.0), (DURATION, labels, stamp, duration)])
        prom.windows.return_value = []
        samples.append((STEP, {"job_name": "train", "rank": "1"}, 93, 120.0))
        prom.matrix.return_value = [
            {"metric": {"__name__": metric, **labels}, "values": [(stamp / 1000, str(value))]}
            for metric, labels, stamp, value in samples
        ]
        summary = Summary(prom)
        result = dispatch(summary, "overview", {"job": ["train"], "from": ["90"], "to": ["130"]})
        row = result["rows"][0]
        self.assertEqual(result["latest_step"], 4)
        self.assertEqual((row["count"], row["mean"], row["spread"]), (2, 5000, 2000))
        self.assertEqual(prom.matrix.call_args.args[1]["job_name"], "train")
        self.assertTrue(all(call.args[1].get("job_name") == "train" for call in prom.windows.call_args_list))

    @patch("query.summary.time", return_value=1500)
    def test_recent_uses_last_actual_step_without_optional_metric(self, _):
        prom = Mock()
        prom.vector.side_effect = [
            [],
            [{"metric": {"rank": "0", "job_name": "train"}, "value": [1500, "1000"]}],
            [{"metric": {"rank": "0"}, "value": [1500, "2"]}],
        ]
        result = dispatch(Summary(prom), "recent", {"job": ["train"]})
        self.assertEqual(result, {"step": 2, "received": 1000, "source": "step", "state": None})
        self.assertIn("[7d]", prom.vector.call_args_list[1].args[0])

    @patch("query.summary.time", return_value=1500)
    def test_recent_prefers_receiver_timestamp_when_available(self, _):
        prom = Mock()
        prom.vector.side_effect = [
            [{"metric": {"rank": "0"}, "value": [1500, "1495"]}],
            [{"metric": {"rank": "0"}, "value": [1500, "36"]}],
            [{"metric": {}, "value": [1500, "1497"]}],
        ]
        self.assertEqual(
            dispatch(Summary(prom, received_metric="receiver"), "recent", {"job": ["train"]}),
            {"step": 36, "received": 1497, "source": "receiver", "state": None},
        )

    @patch("query.summary.time", return_value=1500)
    def test_node_heartbeat_is_independent_of_steps_and_includes_last_offline_members(self, _):
        def heartbeat(ip, stamp, rank=None):
            labels = {"node_ip": ip}
            if rank is not None:
                labels["rank"] = str(rank)
            return {"metric": labels, "value": [1500, str(stamp)]}

        prom = Mock()
        prom.vector.side_effect = [
            [heartbeat("10.0.0.1", 1499), heartbeat("10.0.0.2", 800)],
            [heartbeat("10.0.0.1", 1499, 1), heartbeat("10.0.0.1", 1484, 2)],
            [heartbeat("10.0.0.2", 800, 2), heartbeat("10.0.0.2", 785, 1)],
        ]
        result = dispatch(Summary(prom), "nodes", {"job": ["train"]})
        self.assertEqual(
            result["nodes"],
            [
                {"ip": "10.0.0.1", "lastSeen": 1499, "online": True, "ranks": [1]},
                {"ip": "10.0.0.2", "lastSeen": 800, "online": False, "ranks": [2]},
            ],
        )
        self.assertIn("node_ip=~", prom.vector.call_args.args[0])

    def test_no_heartbeat_reports_no_nodes(self):
        prom = Mock()
        prom.vector.return_value = []
        result = dispatch(Summary(prom), "nodes", {"job": ["train"]})
        self.assertEqual(result["nodes"], [])
        prom.vector.assert_called_once()


class KdeOptionsTest(unittest.TestCase):
    def test_rank_and_filter_choices_use_exact_step_and_stream_labels(self):
        prometheus = Mock()
        samples = [
            (OP_STEP, {"rank": rank, "device": device, "stream": stream, "operator_type": operator}, stamp, step)
            for rank, device, stream, operator, stamp, step in (
                ("02", "1", "40", "allReduce", 10, 12),
                ("02", "1", "40", "allReduce", 11, 12),
                ("02", "2", "41", "allGather", 11, 12),
                ("02", "2", "42", "broadcast", 11, 13),
                ("10", "2", "42", "broadcast", 11, 12),
                ("all", "0", "40", "allReduce", 11, 12),
            )
        ]

        def rows(metrics, matchers, start, end):
            if metrics == [STEP]:
                self.assertEqual(matchers, {"job_name": "job", "rank": "02"})
                return [(STEP, matchers, 10, 12), (STEP, matchers, 11, 12)]
            return (
                row
                for row in samples
                if start <= row[2] <= end and ("rank" not in matchers or row[1]["rank"] == matchers["rank"])
            )

        prometheus.rows.side_effect = rows
        summary = Summary(prometheus)
        params = {
            "job": ["job"],
            "from": ["5"],
            "to": ["25"],
            "step": ["12"],
            "kind": ["Communication"],
        }
        with self.assertRaises(ValueError):
            dispatch(summary, "kde-options", params)
        with patch("query.summary.step_windows", return_value=[(10, 11)]):
            choices = dispatch(summary, "kde-options", {**params, "rank": ["02"]})["choices"]
        self.assertEqual(
            [(row["stream"], row["operator"]) for row in choices], [("40", "allReduce"), ("41", "allGather")]
        )
        prometheus.rows.assert_called_with(
            [OP_STEP],
            {
                "job_name": "job",
                "operator_kind": "Communication",
                "operator_scope": "stream",
                "rank": "02",
            },
            11,
            11,
        )


class RankSearchTest(unittest.TestCase):
    def test_bounded_vector_numeric_order_and_invalid_prefix(self):
        prom = Mock()
        prom.vector.return_value = [{"metric": {"rank": rank}} for rank in ("100", "10", "101", "1")]
        summary = Summary(prom)
        params = {"job": ["job"], "from": ["1"], "to": ["200"], "q": ["1"], "limit": ["3"]}
        expected = {"ranks": ["1", "10", "100"], "more": True}
        self.assertEqual(dispatch(summary, "rank-search", params), expected)
        self.assertEqual(dispatch(summary, "rank-search", params), expected)
        prom.vector.assert_called_once()
        expr = prom.vector.call_args.args[0]
        for part in ("bottomk(4,", "present_over_time(", "msmonitor_step_index", 'rank=~"1[0-9]*"'):
            self.assertIn(part, expr)
        for text in ["r1", "1|.*", "-2"]:
            self.assertEqual(dispatch(summary, "rank-search", {**params, "q": [text]}), {"ranks": [], "more": False})
        self.assertEqual(prom.vector.call_count, 1)
        for size in ("0", "101"):
            with self.assertRaises(ValueError):
                dispatch(summary, "rank-search", {**params, "limit": [size]})


class KdeRankReadsTest(unittest.TestCase):
    def test_options_and_profile_reuse_step_stamps_and_never_read_other_ranks(self):
        prom = Mock()
        summary = Summary(prom)
        params = {
            "job": ["job"],
            "from": ["1"],
            "to": ["40000"],
            "rank": ["42"],
            "step": ["7"],
            "kind": ["Communication"],
            "operator": ["AllReduce"],
        }

        def rows(metrics, filters, left, right):
            self.assertEqual(filters["rank"], "42")
            if metrics == [STEP]:
                return [(STEP, filters, left, 7), (STEP, filters, right, 8)]
            self.assertEqual(left, right)
            self.assertIn(left, (100, 30000))
            result = []
            for group in ["tp0", "tp1"]:
                labels = {**filters, "stream": "3", "device": "0", "operator_type": "AllReduce", "comm_group": group}
                result.append((OP_STEP, labels, left, 7))
                if len(metrics) > 1:
                    for metric in metrics[1:]:
                        labelled = (
                            {**labels, "cluster": "0"} if metric.endswith(("seconds", "cluster_calls")) else labels
                        )
                        result.append((metric, labelled, left, 2 if left == 100 else 4))
            return result

        prom.rows.side_effect = rows
        with patch("query.summary.step_windows", return_value=[(100, 120), (30000, 30020)]) as windows:
            choices = dispatch(summary, "kde-options", params)["choices"]
            self.assertEqual({choice["operator"] for choice in choices}, {"AllReduce"})
            profiles = dispatch(summary, "kde", params)["profiles"]
            windows.assert_called_once()
        self.assertEqual([(p["comm_group"], p["calls"]) for p in profiles], [("tp0", 4), ("tp1", 4)])
        self.assertEqual([p["clusters"][0]["p50"] for p in profiles], [4000, 4000])


class OperatorDomainTrendTest(unittest.TestCase):
    def setUp(self):
        self.prom = Mock()
        self.summary = Summary(self.prom)
        self.summary.group_history = Mock(
            return_value={
                0: {5: {"g0": "dp", "g1": "dp"}, 25: {"g2": "tp"}},
                1: {5: {"g0": "dp", "g1": "dp"}},
                2: {5: {"g3": "pp"}},
            }
        )
        # The operator stream is self-contained: no separate STEP series is present.
        self.prom.labels.side_effect = lambda metric, *_: ["0", "1", "2", "all"] if metric == OP_STEP else []
        self.base = {
            "job": ["demo"],
            "from": ["1"],
            "to": ["50"],
            "kind": ["Communication"],
            "operators": ['["AllReduce","Missing"]'],
        }

    @staticmethod
    def batch(matchers):
        return {int(x) for x in matchers["rank=~"].removeprefix("0*(").removesuffix(")").split("|")}

    def test_scope_membership_is_applied_at_each_stream_report_before_latest_retry(self):
        data = []

        def add(rank, stream, group, stamp, seconds, duration_stamp=None):
            labels = {
                "rank": str(rank),
                "stream": stream,
                "comm_group": group,
                "operator_type": "AllReduce",
                "operator_kind": "Communication",
            }
            data.extend(((OP_STEP, labels, stamp, 8), (OP_TOTAL, labels, duration_stamp or stamp, seconds)))

        # Includes traffic on groups outside the selected domain. Both streams belong to the rank.
        add(0, "1", "other", 10, 0.03125)
        add(0, "1", "other", 20, 0.0625)
        add(0, "1", "other", 30, 0.125)
        add(0, "2", "g0", 20, 0.250)
        add(1, "8", "other", 15, 0)
        add(2, "2", "g3", 20, 0.500)
        add(2, "9", "g3", 30, 99, duration_stamp=31)
        self.prom.windows.side_effect = lambda metrics, filters, *_args, **_kw: [
            [row for row in data if int(row[1]["rank"]) in self.batch(filters)]
        ]
        params = dict(
            self.base,
            selections=[
                json.dumps(
                    [
                        {},
                        {"framework": "dp"},
                        {"group": "g0"},
                        {"group": "g1"},
                        {"framework": "tp"},
                        {"group": "absent"},
                    ]
                )
            ],
        )
        response = dispatch(self.summary, "operator-trends", params)
        self.assertEqual(response["unit"], "ms")
        self.assertEqual(len(response["rows"]), 1)
        row = response["rows"][0]
        self.assertEqual(row["step"], 8)
        self.assertEqual(
            [v.get("AllReduce", {}).get("value") for v in row["series"]], [875 / 3, 156.25, 156.25, 156.25, 125.0, None]
        )
        self.assertEqual(
            row["series"][0]["AllReduce"], {"value": 875 / 3, "min": 0.0, "max": 500.0, "ranks": 3, "count": 3}
        )
        self.assertEqual(row["series"][1]["AllReduce"]["ranks"], 2)
        self.assertNotIn("Missing", row["series"][0])
        self.assertEqual(self.prom.windows.call_count, 1)
        filters = self.prom.windows.call_args.args[1]
        self.assertNotIn("comm_group", filters)
        self.assertEqual(filters["operator_type=~"], "AllReduce|Missing")
        self.assertEqual(dispatch(self.summary, "operator-trends", params), response)
        self.assertEqual(self.prom.windows.call_count, 1)

    def test_all_member_options_use_label_index_without_enumerating_ranks_or_topology(self):
        self.prom.labels.side_effect = lambda metric, label, filters, *_: [filters["operator_kind"] + "Op"]
        params = dict(self.base, selections=['[{},{"framework":"tp"}]'])
        self.assertEqual(
            dispatch(self.summary, "operator-trend-options", params),
            {"operators": {"Kernel": ["KernelOp"], "Communication": ["CommunicationOp"]}},
        )
        self.assertEqual(self.prom.labels.call_count, 2)
        self.assertTrue(all(call.args[:2] == (OP_TOTAL, "operator_type") for call in self.prom.labels.call_args_list))
        self.summary.group_history.assert_not_called()
        self.prom.vector.assert_not_called()

    def test_day_trend_limits_hourly_reads_for_ten_thousand_ranks(self):
        self.prom.labels.return_value = [str(rank) for rank in range(10000)]
        self.prom.labels.side_effect = None
        reads = 0

        def matrix(*_):
            nonlocal reads
            reads += 1
            return []

        self.prom.windows.side_effect = partial(Prometheus.windows, self.prom)
        self.prom.rows.side_effect = matrix
        params = dict(self.base, selections=["[{}]"], operators=['["AllReduce"]'], to=[str(DAY)])
        self.assertEqual(dispatch(self.summary, "operator-trends", params)["rows"], [])
        self.assertLessEqual(reads, 3800)
        self.assertGreater(reads, 0)

    def test_empty_domain_reads_no_operator_samples(self):
        params = dict(self.base, selections=['[{"group":"absent"}]'])
        self.assertEqual(dispatch(self.summary, "operator-trends", params), {"unit": "ms", "rows": []})
        self.prom.labels.assert_not_called()
        self.prom.windows.assert_not_called()

    def test_options_exclude_types_only_reported_after_leaving_selected_cohort(self):
        sample_names = [(10, "Kernel", "MatMul"), (26, "Kernel", "Changed"), (27, "Communication", "Broadcast")]
        self.prom.rows.return_value = [
            (OP_STEP, {"rank": "0", "operator_kind": kind, "operator_type": name}, stamp, 8)
            for stamp, kind, name in sample_names
        ]
        self.prom.vector.return_value = [{"metric": {"operator_kind": "Communication", "operator_type": "AllReduce"}}]
        params = dict(self.base, selections=['[{"framework":"dp"},{"group":"g1"}]'])
        result = dispatch(self.summary, "operator-trend-options", params)
        self.assertEqual(result, {"operators": {"Kernel": ["MatMul"], "Communication": ["AllReduce"]}})
        self.assertEqual(self.batch(self.prom.rows.call_args.args[1]), {0})
        self.assertIn('rank=~"0*(1)"', self.prom.vector.call_args.args[0])
        self.prom.labels.assert_not_called()


class OperatorRankComparisonTest(unittest.TestCase):
    def setUp(self):
        self.prom = Mock()
        self.summary = Summary(self.prom)
        self.params = {
            "job": ["run"],
            "from": ["0"],
            "to": ["100"],
            "step": ["8"],
            "operators": ['{"Kernel":["Shared"],"Communication":["Shared"]}'],
        }
        self.history = {rank: {2: {f"group_{rank // 2}": "dp", "world": "default"}} for rank in range(67)}
        self.history[0][50] = {"new": "tp", "world": "default"}
        self.summary.group_history = Mock(return_value=self.history)
        self.prom.vector.return_value = [{"metric": {"rank": str(rank)}} for rank in range(68)]
        self.prom.labels.return_value = [str(r) for r in range(68)]
        self.reads = []
        self.prom.rows.side_effect = self.rows

    def rows(self, metrics, filters, left, right):
        self.reads.append((metrics, filters))
        if metrics == [STEP]:
            return [(STEP, {"rank": str(rank)}, 10, 8) for rank in range(68) if rank != 4]
        ranks = [int(r) for r in filters["rank=~"].removeprefix("0*(").removesuffix(")").split("|")]
        kind = filters["operator_kind"]
        result = []

        def emit(rank, stream, stamp, duration, step=8, duration_stamp=None):
            labels = {
                "rank": str(rank),
                "stream": str(stream),
                "operator_kind": kind,
                "operator_type": "Shared",
                "comm_group": "other_group",
            }
            result.extend([(OP_STEP, labels, stamp, step), (OP_TOTAL, labels, duration_stamp or stamp, duration)])

        for rank in ranks:
            if rank == 0:
                if kind == "Kernel":
                    emit(rank, 1, 10, 0.125)
                    emit(rank, 1, 12, 0.250)
                    emit(rank, 2, 10, 0.250)
                    emit(rank, 1, 60, 0.500)
                else:
                    emit(rank, 1, 10, 0.03125)
            elif rank in (1, 2) and kind == "Kernel":
                emit(rank, 1, 10, 0.700)
            elif rank == 3 and kind == "Communication":
                emit(rank, 1, 10, 0.800)
            elif rank == 4 and kind == "Kernel":
                emit(rank, 1, 10, 0)
            elif rank == 5 and kind == "Kernel":
                emit(rank, 1, 10, 50, duration_stamp=11)
                emit(rank, 2, 20, 60, step=9)
        return result

    def query(self, path="operator-ranks", **values):
        return dispatch(self.summary, path, {**self.params, **{k: [str(v)] for k, v in values.items()}})

    def test_global_sort_missing_zero_paging_overview_and_category(self):
        result = self.query(page_size=2, sort="Kernel:Shared")
        self.assertEqual((result["total"], result["reported"], result["max_ms"]), (68, 5, 800))
        self.assertEqual([r["rank"] for r in result["rows"]], [0, 1])
        self.assertEqual(result["rows"][0]["values"], {"Kernel": {"Shared": 750}, "Communication": {"Shared": 31.25}})
        self.assertEqual(result["overview_operator"], {"kind": "Kernel", "name": "Shared"})
        self.assertEqual(len(result["overview"]), 32)
        self.assertEqual(sum(x["count"] for x in result["overview"]), 68)
        self.assertEqual(result["overview"][0], {"first": 0, "last": 1, "count": 2, "max_ms": 750, "max_rank": 0})
        self.assertIsNone(result["overview"][-1]["max_rank"])
        reads = len(self.reads)
        page2 = self.query(page=2, page_size=2, sort="Kernel:Shared")
        self.assertEqual([r["rank"] for r in page2["rows"]], [2, 4])
        self.assertEqual(page2["rows"][1]["values"]["Kernel"], {"Shared": 0})
        comm = self.query(page_size=2, sort="Communication:Shared", order="asc")
        self.assertEqual([r["rank"] for r in comm["rows"]], [0, 3])
        asc = self.query(page_size=4, sort="Kernel:Shared", order="asc")
        self.assertEqual([r["rank"] for r in asc["rows"]], [4, 1, 2, 0])
        end = self.query(page_size=32, page=999, sort="Kernel:Shared")
        self.assertEqual(end["page"], 3)
        self.assertTrue(all("Shared" not in r["values"]["Kernel"] for r in end["rows"]))
        self.assertEqual(end["max_ms"], 800)
        self.assertEqual(len(self.reads), reads)

    def test_domain_snapshots_and_range_intersection_retain_missing_members(self):
        data = self.query(selections='[{"framework":"dp"}]', ranks="0,2-4,4-8,1000000-9999999999")
        self.assertEqual([r["rank"] for r in data["rows"]], [0, 2, 3, 4, 5, 6, 7, 8])
        self.assertEqual(data["rows"][0]["values"]["Kernel"]["Shared"], 500)
        self.assertEqual(data["rows"][4]["values"]["Kernel"], {})
        self.assertEqual(data["overview"], [])
        miss = self.query(selections='[{"group":"absent"}]')
        self.assertEqual((miss["total"], miss["reported"], miss["max_ms"], miss["rows"]), (0, 0, None, []))
        for args in [dict(page_size=65), dict(sort="Kernel:Unknown"), dict(ranks="9-2"), dict(ranks="1,,2")]:
            with self.assertRaises(ValueError):
                self.query(**args)

    def test_search_returns_member_previews_and_domain_filtered_ranks(self):
        f = self.query("group-search", list="frameworks", q="DP", limit=10)
        self.assertEqual(f["items"][0]["id"], "dp")
        self.assertEqual(f["items"][0]["count"], 67)
        self.assertEqual(f["items"][0]["sample_ranks"], list(range(8)))
        g = self.query("group-search", list="groups", framework="dp", q="65")
        self.assertIn("group_32", [row["id"] for row in g["items"]])
        r = self.query("group-search", list="ranks", selections='[{"group":"group_32"}]', q="6", limit=1)
        self.assertEqual(r, {"items": [{"id": "64"}], "more": True})
        self.assertEqual(self.query("group-search", list="ranks", selections='[{"group":"absent"}]')["items"], [])

    def test_type_options_only_include_reported_step_and_selected_members(self):
        def samples(metrics, filters, left, right):
            if filters["operator_kind"] != "Kernel":
                return []
            rows = []
            for rank, stamp, step, name in [
                (0, 10, 7, "MatMulV2"),
                (0, 12, 8, "Current"),
                (0, 60, 8, "AfterLeaving"),
                (1, 12, 8, "OtherRank"),
            ]:
                if rank not in OperatorDomainTrendTest.batch(filters):
                    continue
                labels = {"rank": str(rank), "operator_kind": "Kernel", "operator_type": name}
                rows.extend([(OP_STEP, labels, stamp, step), (OP_TOTAL, labels, stamp, 0.0)])
            return rows

        self.prom.rows.side_effect = samples
        args = {"selections": '[{"framework":"dp"}]', "ranks": "0"}
        options = self.query("operator-rank-options", **args)["operators"]
        self.assertEqual(options, {"Kernel": ["Current"], "Communication": []})
        self.assertEqual(self.query("operator-rank-options", step=7, **args)["operators"]["Kernel"], ["MatMulV2"])
        self.assertEqual(self.query("operator-rank-options", ranks="1")["operators"]["Kernel"], ["OtherRank"])
        self.assertEqual(
            self.query("operator-rank-options", selections='[{"group":"absent"}]')["operators"]["Kernel"], []
        )

    def test_member_transitions_cache_is_reused_across_sort_operator_or_rank_selection(self):
        from query.l2 import selection_plan

        opts = dict(selections='[{"framework":"dp"}]')
        with patch("query.operator_ranks.selection_plan", wraps=selection_plan) as plan:
            self.query(**opts)
            self.query(**opts, operators='{"Kernel":["Shared"]}', ranks="0-1")
            plan.assert_called_once()
