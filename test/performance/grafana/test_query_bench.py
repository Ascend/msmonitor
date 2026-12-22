# Copyright (c) 2026 Huawei Technologies Co.,Ltd.
# MindStudio is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Regression checks for the Rank tables in the fully reported L2/L3 benchmark."""

import unittest
from types import SimpleNamespace

from query_bench import valid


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
