"""Standalone checks. Run with python3 -m unittest test_synthetic."""

import io
import json
import unittest
from contextlib import redirect_stderr
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from generate import METRICS, emit, manifest, options, rows
from readback import export_url, readback
from scale_report import page_times


class SyntheticTest(unittest.TestCase):
    def test_step_layout(self):
        args = options(["--end", "1797337440000", "--steps", "501", "--ranks", "9"])
        data = list(rows(args))
        self.assertEqual(sum(len(r["values"]) for r in data), 6 * 501 * 9 + 11 * 3)
        self.assertEqual(manifest(args)["series"], 65)
        for name, row in zip(METRICS, data):
            self.assertEqual(row["metric"], {"job_name": "synthetic", "rank": "0", "__name__": "msmonitor_" + name})
            self.assertEqual(row["timestamps"], data[0]["timestamps"])
        self.assertEqual(data[6]["values"], [501])
        self.assertEqual(data[0]["values"], list(range(1, 501)))
        for i, end in enumerate(data[0]["timestamps"]):
            self.assertEqual(end / 1000, data[5]["values"][i])
            self.assertAlmostEqual(end / 1000 - data[4]["values"][i], data[1]["values"][i], places=6)
        self.assertLess(data[0]["timestamps"][-1], data[6]["timestamps"][0])
        self.assertEqual(data[-1]["metric"]["node_ip"], "10.0.0.2")
        self.assertEqual(data[-1]["metric"]["rank"], "8")
        self.assertEqual(data[-1]["values"], data[-2]["values"])

    def test_repeatable(self):
        def output(seed):
            buf = io.BytesIO()
            emit(options(["--seed", seed, "--end", "1797337440000", "--ranks", "1"]), buf)
            return buf.getvalue()

        self.assertEqual(output("42"), output("42"))
        self.assertNotEqual(output("42"), output("43"))
        self.assertEqual(len([json.loads(line) for line in output("42").splitlines()]), 8)

    def test_heartbeat_only(self):
        beats = list(rows(options(["--ranks", "1", "--heartbeat-only", "--end", "60000"])))
        self.assertEqual(len(beats), 2)
        self.assertEqual(beats[0]["timestamps"], [30000, 45000, 60000])
        self.assertEqual(beats[1]["values"], [30, 45, 60])

    def test_scale(self):
        self.assertEqual(manifest(options(["--ranks", "10240"]))["samples"], 6178560)

    def test_100k_15_minute_window(self):
        args = options("--ranks 100000 --steps 180 --period-ms 5000 --level all --beats 0".split())
        job = manifest(args)
        self.assertEqual(job["end"] - job["start"], 900000)
        self.assertEqual(job["samples"], 2412200000)

    def test_invalid(self):
        for arg in ("--ranks 0", "--jitter 1", "--steps -1", "--per-node 0", "--job a/b"):
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                options(arg.split())

    def test_page_validation(self):
        job = manifest(options([]))
        requests = [
            dict(job=job["job"], path=p, at=1, done=11, code=200) for p in ("overview", "rank-trend", "nodes", "recent")
        ]
        requests[0].update(n=100, last=100, min=16, max=16)
        requests[1].update(n=100, last=100)
        requests[2].update(online=2, ranks=16)
        requests[3].update(step=100)
        page = dict(requests=requests, errors=[], ms=20)
        self.assertEqual(page_times(page, job), [0.02] + [0.01] * 4)
        requests[2].update(online=1)
        self.assertIsNone(page_times(page, job))
        requests[2].update(online=2)
        requests[1].update(partial=True)
        self.assertIsNone(page_times(page, job))


class ReadbackTest(unittest.TestCase):
    def check_import(self, args, data):
        job = manifest(args)
        body = b"".join((json.dumps(row) + "\n").encode() for row in data)
        with patch("readback.urlopen", side_effect=lambda *a, **kw: io.BytesIO(body)), patch("readback.time.sleep"):
            self.assertEqual(readback(job), dict(job=args.job, series=job["series"], samples=job["samples"]))

    def test_readback_modes(self):
        for flags in (["--beats", "0"], [], ["--heartbeat-only"], ["--steps", "1"]):
            with self.subTest(flags=flags):
                args = options(["--ranks", "9", "--end", "1797337440000", *flags])
                job = manifest(args)
                data = list(rows(args))
                params = parse_qs(urlsplit(export_url(job)).query)
                selector = params["match[]"][0]
                self.assertEqual("step_index" in selector, bool(args.steps))
                self.assertEqual("process_heartbeat" in selector, bool(args.beats))
                self.assertEqual("rank_heartbeat" in selector, bool(args.beats))
                start = int(params["start"][0])
                self.assertEqual(start, min(job["start"], args.end - 30000) if args.beats else job["start"])
                self.assertLessEqual(start, min(row["timestamps"][0] for row in data))
                self.assertEqual(job["start"], args.end - args.steps * args.period_ms)
                self.check_import(args, data)

    def test_missing_samples(self):
        args = options(["--ranks", "1", "--steps", "2"])
        for metric in ("step_index", "process_heartbeat", "rank_heartbeat"):
            with self.subTest(metric=metric):
                data = list(rows(args))
                row = next(r for r in data if r["metric"]["__name__"] == "msmonitor_" + metric)
                row["values"].pop()
                row["timestamps"].pop()
                with self.assertRaisesRegex(ValueError, "incomplete import"):
                    self.check_import(args, data)

    def test_wrong_rank_node_with_same_sample_count(self):
        args = options(["--ranks", "9", "--heartbeat-only"])
        data = list(rows(args))
        data[-1]["metric"]["node_ip"] = "10.0.0.1"
        with self.assertRaisesRegex(ValueError, "incomplete import"):
            self.check_import(args, data)
