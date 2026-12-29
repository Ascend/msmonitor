# Copyright (c) 2026 Huawei Technologies Co.,Ltd.
# MindStudio is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Multi-level synthetic data, validation and version comparison."""

import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from compare import compare
from generate import manifest, options, rows
from readback import readback
from scale import case_name, cases, proxy_timeout, query, snapshot, valid
from scale_report import page_times


def inputs(level, steps=2, ranks=1):
    return options(
        ["--level", level, "--ranks", str(ranks), "--steps", str(steps), "--end", "1797337440000", "--beats", "0"]
    )


class WorkloadTest(unittest.TestCase):
    def test_effective_proxy_timeout_comes_from_grafana(self):
        with patch.dict(os.environ, GRAFANA_PORT="28300"), patch("scale.urlopen") as request:
            request.return_value = io.BytesIO(b'{"dataproxy":{"timeout":"30"}}')
            self.assertEqual(proxy_timeout(), 30)
            self.assertEqual(request.call_args.args[0].full_url, "http://127.0.0.1:28300/api/admin/settings")

    def test_client_timeout_default_and_override(self):
        job = manifest(inputs("l1"))
        for setting, expected in ((None, 210), ("240", 240)):
            env = {"GRAFANA_PORT": "28300"}
            if setting:
                env["BENCH_API_TIMEOUT"] = setting
            with patch.dict(os.environ, env, clear=True), patch("scale.urlopen", side_effect=TimeoutError()) as request:
                record = query(job, 1, "overview", {}, Path("."))
                self.assertFalse(record["valid"])
                self.assertEqual(request.call_args.kwargs["timeout"], expected)

    def test_dimensions_and_counts(self):
        for level, per_step in (("l1", 6), ("l2", 20), ("l3", 120), ("all", 134)):
            with self.subTest(level=level):
                args = inputs(level, steps=501)
                job = manifest(args)
                data = list(rows(args))
                topology = 0 if level == "l1" else 2
                self.assertEqual(job["samples"], per_step * 501 + topology)
                self.assertEqual(job["series"], per_step + topology)
                self.assertEqual(sum(len(r["values"]) for r in data), job["samples"])
                self.assertEqual(len({tuple(sorted(r["metric"].items())) for r in data}), job["series"])
                self.assertEqual(data, list(rows(args)))
                for row in data:
                    if row["metric"]["__name__"] == "msmonitor_comm_group_member":
                        self.assertEqual(row["timestamps"], data[0]["timestamps"][:1])
                    else:
                        self.assertIn(row["timestamps"], (data[0]["timestamps"], data[-1]["timestamps"]))

    def test_coverage_and_operators(self):
        data = list(rows(inputs("all")))
        scopes = {r["metric"]["scope"]: r["values"][0] for r in data if "scope" in r["metric"]}
        self.assertAlmostEqual(scopes["overlap"] + scopes["uncovered_communication"], scopes["communication"])
        self.assertAlmostEqual(scopes["kernel_active"] + scopes["uncovered_communication"] + scopes["observed_free"], 1)
        operators = [r for r in data if r["metric"]["__name__"] == "msmonitor_operator_step_id"]
        self.assertEqual(len(operators), 6)
        self.assertTrue(all(r["values"] == [1, 2] and r["metric"]["operator_scope"] == "stream" for r in operators))
        self.assertEqual({r["metric"]["operator_kind"] for r in operators}, {"Kernel", "Communication"})
        self.assertEqual({r["metric"]["cluster"] for r in data if "cluster" in r["metric"]}, {"0", "1"})

    def test_readback_checks_labels_and_split_series(self):
        args = inputs("all", steps=501)
        data = list(rows(args))
        job = manifest(args)

        def response(*_args, **_kwargs):
            return io.BytesIO(b"".join((json.dumps(row) + "\n").encode() for row in data))

        with patch("readback.urlopen", response), patch("readback.time.sleep"):
            self.assertEqual(readback(job)["samples"], job["samples"])
            data[-1]["metric"]["stream"] = "99"
            with self.assertRaisesRegex(ValueError, "incomplete import"):
                readback(job)

    def test_multilevel_overhead_is_not_added_to_heartbeats(self):
        args = options(["--level", "all", "--heartbeat-only", "--ranks", "9"])
        self.assertEqual(manifest(args)["series"], 11)
        self.assertEqual(len(list(rows(args))), 11)


class DashboardTest(unittest.TestCase):
    def test_level_selection(self):
        names = {}
        for level in ("l1", "l2", "l3", "all"):
            names[level] = [case_name(p, opts) for p, opts in cases(manifest(inputs(level)))]
        self.assertEqual(names["l1"], ["overview"])
        self.assertEqual(names["l2"], ["groups", "ranges", "coverage-duration", "coverage-ranks"])
        self.assertIn("operator-trends-Kernel", names["l3"])
        self.assertIn("kde-Communication", names["l3"])
        self.assertCountEqual(names["all"], set(names["l1"] + names["l2"] + names["l3"]))

    def test_invalid_synthetic_trends(self):
        job = manifest(inputs("all", steps=1))
        stat = {"ranks": 1, "value": 1.0}
        values = dict.fromkeys(("forward", "backward", "dataloader"), stat)
        result = {"rows": [{"step": 1, "series": [values]}]}
        self.assertTrue(valid(job, "ranges", {}, result))
        values.pop("backward")
        self.assertFalse(valid(job, "ranges", {}, result))
        opts = {"operators": ["MatMulV2"], "kind": "Kernel"}
        result["rows"][0]["series"] = [{"MatMulV2": stat}]
        self.assertTrue(valid(job, "operator-trends", opts, result))
        stat["value"] = float("nan")
        self.assertFalse(valid(job, "operator-trends", opts, result))

    def test_kde_checks_both_streams_and_cluster_totals(self):
        profile = {"count": 2, "calls": 100, "clusters": [{"calls": 50, "min": 1, "p50": 2, "p99": 3, "max": 4}] * 2}
        profiles = [dict(profile, stream=str(i)) for i in (2, 3)]
        opts = {"kind": "Communication", "operator": "hcom_allReduce_"}
        job = manifest(inputs("l3"))
        self.assertTrue(valid(job, "kde", opts, {"profiles": profiles}))
        self.assertFalse(valid(job, "kde", opts, {"profiles": profiles[:1]}))
        profiles[1]["calls"] = 99
        self.assertFalse(valid(job, "kde", opts, {"profiles": profiles}))

    def test_progressive_page_requires_complete_final_result(self):
        job = manifest(inputs("l2"))
        requests = [
            dict(job=job["job"], path=p, at=2, done=12, code=200, data={"complete": True}) for p, _ in cases(job)
        ]
        page = dict(spec="synthetic/2/l2", requests=requests, errors=[], ms=20)
        requests.insert(0, dict(requests[1], at=1, done=2, partial=True))
        with patch("scale_report.valid", side_effect=lambda _j, _p, _o, data: data["complete"]):
            self.assertEqual(page_times(page, job), [0.02, 0.01, 0.011, 0.01, 0.01])
            requests[2]["partial"] = True
            self.assertIsNone(page_times(page, job))
            requests[2]["partial"] = False
            requests[2]["data"]["complete"] = False
            self.assertIsNone(page_times(page, job))
            requests.pop(2)
            self.assertIsNone(page_times(page, job))

    def test_compare_rejects_mismatched_results_and_missing_rounds(self):
        job = manifest(inputs("all"))
        with tempfile.TemporaryDirectory() as directory:
            before, after = (Path(directory) / name for name in ("before", "after"))
            for root in (before, after):
                root.mkdir()
                (root / "jobs.jsonl").write_text(json.dumps(job))
                (root / "config.json").write_text(json.dumps(dict(runs=1, pages=0)))
                records = []
                for path, opts in cases(job):
                    name = case_name(path, opts)
                    snapshot(root, job, name).write_text('{"value":1.0}')
                    records.append(json.dumps(dict(job=job["job"], run=0, case=name, valid=True, seconds=1)))
                (root / "api.jsonl").write_text("\n".join(records))
            self.assertIn("API operator-ranks", compare(before, after))
            snapshot(after, job, "operator-ranks").write_text('{"value":2.0}')
            with self.assertRaisesRegex(ValueError, "result mismatch"):
                compare(before, after)
            (after / "api.jsonl").write_text("\n".join(records[:-1]))
            with self.assertRaisesRegex(ValueError, "invalid measurements"):
                compare(before, after)
