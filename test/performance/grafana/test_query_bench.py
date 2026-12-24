# Copyright (c) 2026 Huawei Technologies Co.,Ltd.
# MindStudio is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Regression checks for response validation in the fully reported L2/L3 benchmark."""

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from query_bench import equivalent, measure, valid


class ResponseTest(unittest.TestCase):
    def setUp(self):
        self.args = SimpleNamespace(
            job="train", start=0, end=100, last=1, steps=1, ranks=1, kernel="MatMul", communication="AllReduce"
        )

    def test_equivalent_checks_nested_types_in_both_directions(self):
        for a, b in (({}, None), ([], None), ([], {}), ([], ""), (1.0, "1"), (True, 1), (False, 0.0)):
            with self.subTest(a=a, b=b):
                self.assertFalse(equivalent({"rows": [a]}, {"rows": [b]}))
                self.assertFalse(equivalent({"rows": [b]}, {"rows": [a]}))
        self.assertTrue(equivalent([True, None, 1.0], [True, None, 1.0 + 1e-11]))
        self.assertFalse(equivalent([1.0], [1.1]))

    def test_invalid_response_containers(self):
        for path in ("ranges", "operator-ranks", "operator-rank-options"):
            for result in (None, [], {}, {"rows": {}}, {"rows": [None]}, {"operators": []}):
                with self.subTest(path=path, result=result):
                    self.assertFalse(valid(self.args, path, {}, result))

    def test_operator_choices_require_lists(self):
        for kernel in (None, "MatMul", {"MatMul": True}, []):
            result = {"operators": {"Kernel": kernel, "Communication": ["AllReduce"]}}
            self.assertFalse(valid(self.args, "operator-trend-options", {}, result))

    def test_rank_table_rejects_boolean_counts_and_ids(self):
        row = {"rank": 0, "values": {"Kernel": {"MatMul": 1.0}, "Communication": {"AllReduce": 0.0}}}
        result = {"step": 1, "total": 1, "reported": 1, "rows": [row]}
        self.assertTrue(valid(self.args, "operator-ranks", {}, result))
        for field in ("step", "total", "reported"):
            with self.subTest(field=field):
                self.assertFalse(valid(self.args, "operator-ranks", {}, {**result, field: True}))
        row["rank"] = False
        self.assertFalse(valid(self.args, "operator-ranks", {}, result))

    def test_trends_require_well_formed_steps_and_stats(self):
        stat = {"ranks": 1, "value": 0.0}
        row = {"step": 1, "series": [{"MatMul": stat}]}
        options = {"operators": ["MatMul"]}
        self.assertTrue(valid(self.args, "operator-trends", options, {"rows": [row]}))
        for series in (
            None,
            [],
            {},
            [None],
            [[]],
            [{}],
            [{"MatMul": None}],
            [{"MatMul": {}}],
            [{"MatMul": {"ranks": 1}}],
            [{"MatMul": {**stat, "value": False}}],
            [{"MatMul": {**stat, "ranks": True}}],
        ):
            with self.subTest(series=series):
                result = {"rows": [{"step": 1, "series": series}]}
                self.assertFalse(valid(self.args, "operator-trends", options, result))
        for bad in ({"step": 1}, {"series": row["series"]}, {**row, "step": True}):
            self.assertFalse(valid(self.args, "ranges", {}, {"rows": [bad]}))

    def test_measure_reports_path_and_options_on_invalid_response(self):
        with (
            patch("query_bench.cases", return_value=[("coverage-ranks", {"step": 1})]),
            patch("query_bench.http_query", return_value={}),
            self.assertRaisesRegex(ValueError, "http result for coverage-ranks .*'step': 1"),
        ):
            measure(self.args, None)


class RankTableTest(unittest.TestCase):
    def setUp(self):
        self.args = SimpleNamespace(last=59, ranks=2, kernel="MatMul", communication="AllReduce")
        self.coverage = {
            "overlap": 0,
            "uncovered_communication": 1.5,
            "communication": 1.5,
            "kernel_active": 3.0,
            "observed_free": 0.0,
        }
        self.operators = {"Kernel": {"MatMul": 0.0}, "Communication": {"AllReduce": 1.5}}

    def check_table(self, path, values):
        result = {
            "step": 59,
            "total": 2,
            "rows": [{"rank": rank, "values": data} for rank, data in enumerate(values)],
        }
        options = {}
        if path == "operator-ranks":
            result["reported"] = 2
            options["operators"] = {"Kernel": ["MatMul"], "Communication": ["AllReduce"]}
        return valid(self.args, path, options, result)

    def test_zero_durations_are_valid(self):
        self.assertTrue(self.check_table("coverage-ranks", [self.coverage, self.coverage]))
        self.assertTrue(self.check_table("operator-ranks", [self.operators, self.operators]))

    def test_missing_coverage_is_rejected_on_any_row(self):
        for bad in (None, {}, dict.fromkeys(self.coverage), {"overlap": 1.0}):
            with self.subTest(values=bad):
                self.assertFalse(self.check_table("coverage-ranks", [self.coverage, bad]))

    def test_each_requested_operator_is_required_per_rank(self):
        for kind in self.operators:
            for missing in (None, {}, {"DifferentOperator": 1.0}):
                with self.subTest(kind=kind, missing=missing):
                    bad = {**self.operators, kind: missing}
                    self.assertFalse(self.check_table("operator-ranks", [self.operators, bad]))

    def test_invalid_durations_are_rejected(self):
        for value in (None, False, -1, "0", float("nan"), float("inf")):
            with self.subTest(value=value):
                l2 = {**self.coverage, "overlap": value}
                l3 = {**self.operators, "Communication": {"AllReduce": value}}
                self.assertFalse(self.check_table("coverage-ranks", [self.coverage, l2]))
                self.assertFalse(self.check_table("operator-ranks", [self.operators, l3]))
