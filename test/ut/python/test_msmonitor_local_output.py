# Copyright (c) 2026 Huawei Technologies Co.,Ltd.
# MindStudio is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Exercise the rank-local writers without an NPU or the native extension."""

import gzip
import json
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "plugin"))

from msmonitor_cli.output import RankOutputs  # noqa: E402


class LocalOutputTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def outputs(self, metrics=None, traces=None, keep=2, compress=True):
        return RankOutputs(metrics, traces, keep, compress)

    def test_rank_workers_never_wait_for_peers_to_compress_or_publish(self):
        writers = self.outputs(self.root, self.root)
        gate = threading.Barrier(2, timeout=10)

        def produce(rank):
            writers.metric_write(rank, 1, 1, f"{rank}\n".encode())

            def render(write):
                write(b'{"rank":')
                gate.wait()
                write(f"{rank}}}".encode())

            writers.trace_write(rank, rank + 1, rank + 10, render)

        for rank in range(2):
            writers.prepare(rank)
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(produce, range(2)))
        for rank in range(2):
            directory = self.root / "step_1" / f"rank_{rank}"
            trace = self.root / f"step_{rank + 1}_{rank + 10}" / directory.name / "trace.json.gz"
            self.assertEqual(json.loads(gzip.decompress(trace.read_bytes())), {"rank": rank})
            self.assertEqual((directory / "metric.jsonl").read_bytes(), f"{rank}\n".encode())

    def test_metric_ranges_are_published_as_plain_jsonl_regardless_of_trace_compression(self):
        for compress in (False, True):
            root = self.root / str(compress)
            writers = self.outputs(metrics=root, compress=compress)
            writers.prepare(0)
            for first, last in ((37, 46), (47, 56), (57, 59)):
                payload = b"".join(f"{step}\n".encode() for step in range(first, last + 1))
                writers.metric_write(0, first, last, payload)
                self.assertEqual((root / f"step_{first}_{last}/rank_0/metric.jsonl").read_bytes(), payload)
            self.assertEqual({p.name for p in root.glob("step_*")}, {"step_37_46", "step_47_56", "step_57_59"})

    def test_independent_metric_ranges_can_have_gaps_or_a_single_step(self):
        writers = self.outputs(metrics=self.root)
        for rank in (0, 1):
            writers.prepare(rank)
        writers.metric_write(0, 0, 0, b"0\n")
        writers.metric_write(0, 20, 21, b"20\n21\n")
        writers.metric_write(1, 0, 20, b"0\n20\n")
        self.assertEqual((self.root / "step_0/rank_0/metric.jsonl").read_bytes(), b"0\n")
        self.assertEqual((self.root / "step_20_21/rank_0/metric.jsonl").read_bytes(), b"20\n21\n")
        self.assertEqual((self.root / "step_0_20/rank_1/metric.jsonl").read_bytes(), b"0\n20\n")

    def test_trace_rotation_keeps_metrics_in_shared_step_directories(self):
        writers = self.outputs(self.root, self.root, keep=1)
        writers.prepare(0)
        writers.trace_write(0, 1, 2, lambda write: write(b"first"))
        writers.metric_write(0, 1, 2, b"1\n2\n")
        writers.metric_write(0, 3, 4, b"3\n4\n")
        writers.trace_write(0, 3, 4, lambda write: write(b"last"))
        first = self.root / "step_1_2/rank_0"
        self.assertEqual(list(first.iterdir()), [first / "metric.jsonl"])
        self.assertEqual((first / "metric.jsonl").read_bytes(), b"1\n2\n")
        last = self.root / "step_3_4/rank_0"
        self.assertEqual((last / "metric.jsonl").read_bytes(), b"3\n4\n")
        self.assertEqual(gzip.decompress((last / "trace.json.gz").read_bytes()), b"last")

    def test_metric_collision_preserves_existing_file_and_removes_staging(self):
        writers = self.outputs(metrics=self.root)
        writers.prepare(0)
        path = self.root / "step_1_2/rank_0/metric.jsonl"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"old\n")
        with self.assertRaises(FileExistsError):
            writers.metric_write(0, 1, 2, b"1\n2\n")
        self.assertEqual(path.read_bytes(), b"old\n")
        self.assertEqual(list(path.parent.iterdir()), [path])

    def test_metric_publish_retries_if_trace_prunes_the_same_rank(self):
        writers = self.outputs(self.root, self.root, keep=1)
        writers.prepare(0)
        writers.trace_write(0, 1, 1, lambda write: write(b"first"))
        create = tempfile.NamedTemporaryFile
        shared = self.root / "step_1/rank_0"

        def prune_before_open(**kwargs):
            if kwargs["dir"] == shared and (shared / "trace.json.gz").exists():
                writers.trace_write(0, 2, 2, lambda write: write(b"second"))
                self.assertFalse(shared.exists())
            return create(**kwargs)

        with mock.patch.object(tempfile, "NamedTemporaryFile", prune_before_open):
            writers.metric_write(0, 1, 1, b"1\n")
        self.assertTrue((self.root / "step_2/rank_0/trace.json.gz").is_file())
        self.assertEqual((self.root / "step_1/rank_0/metric.jsonl").read_bytes(), b"1\n")

    def test_legacy_plain_trace_cannot_be_mixed_with_new_gzip_trace(self):
        path = self.root / "step_1/rank_0/trace.json"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"old")
        writers = self.outputs(traces=self.root)
        writers.prepare(0)
        with self.assertRaises(FileExistsError):
            writers.trace_write(0, 1, 1, lambda write: write(b"new"))
        self.assertEqual(list(path.parent.iterdir()), [path])
        self.assertEqual(path.read_bytes(), b"old")

    def test_metric_performs_one_write_before_publication(self):
        writers = self.outputs(metrics=self.root)
        writers.prepare(0)
        path = self.root / "step_1_2/rank_0/metric.jsonl"
        with (
            tempfile.NamedTemporaryFile(dir=self.root, delete=False) as staging,
            mock.patch.object(tempfile, "NamedTemporaryFile", return_value=staging),
        ):
            write = staging.write

            def inspect(batch):
                self.assertFalse(path.exists())
                return write(batch)

            staging.write = mock.Mock(side_effect=inspect)
            writers.metric_write(0, 1, 2, b"1\n2\n")
        staging.write.assert_called_once_with(b"1\n2\n")
        self.assertEqual(path.read_bytes(), b"1\n2\n")

    def test_short_metric_write_never_publishes_partial_batch(self):
        writers = self.outputs(metrics=self.root)
        writers.prepare(0)
        with (
            tempfile.NamedTemporaryFile(dir=self.root, delete=False) as staging,
            mock.patch.object(tempfile, "NamedTemporaryFile", return_value=staging),
        ):
            write = staging.write
            staging.write = lambda data: write(data[:1])
            with self.assertRaisesRegex(OSError, "short metric write"):
                writers.metric_write(0, 1, 2, b"1\n2\n")
        self.assertFalse(Path(staging.name).exists())
        self.assertEqual(list(self.root.glob("step_*")), [])

    def test_restart_and_pid_change_reserve_one_name_in_both_roots(self):
        metric, trace = self.root / "metrics", self.root / "traces"
        earlier = self.outputs(traces=trace)
        earlier.prepare(3)
        earlier.trace_write(3, 1, 1, lambda write: write(b"0"))
        writers = self.outputs(metric, trace)
        writers.prepare(3)
        writers.metric_write(3, 1, 1, b"1\n")
        writers.trace_write(3, 1, 1, lambda write: write(b"1"))
        writers.prepare(3)
        writers.metric_write(3, 1, 1, b"2\n")
        writers.trace_write(3, 1, 1, lambda write: write(b"2"))
        self.assertFalse((metric / "step_1/rank_3").exists())
        self.assertEqual(gzip.decompress((trace / "step_1/rank_3/trace.json.gz").read_bytes()), b"0")
        for run in (1, 2):
            name = f"rank_3_run_{run}"
            self.assertEqual((metric / "step_1" / name / "metric.jsonl").read_bytes(), f"{run}\n".encode())
            path = trace / "step_1" / name / "trace.json.gz"
            self.assertEqual(gzip.decompress(path.read_bytes()), str(run).encode())

    def test_mount_alias_conflict_stops_retrying_after_rollback(self):
        writers = self.outputs(self.root, self.root)
        # Different device IDs may hide that both roots refer to the same directory.
        with mock.patch.object(Path, "samefile", return_value=False), mock.patch("sys.stderr") as log:
            self.assertFalse(writers.prepare(0))
        self.assertIn("alias", str(log.write.call_args_list))
        self.assertEqual([p.name for p in (self.root / ".runs").iterdir()], ["rank_0"])

    def test_trace_reservation_failure_does_not_suppress_local_or_remote_metrics(self):
        metric, trace = self.root / "metrics", self.root / "traces"
        trace.mkdir()
        conflict = trace / ".runs"
        conflict.touch()
        writers = self.outputs(metric, trace)
        remote = RankOutputs(None, trace, 1, True, remote_metric=True)
        with mock.patch("sys.stderr") as log:
            self.assertFalse(writers.prepare(0))
            self.assertFalse(remote.prepare(1))
        self.assertIn("Trace disabled", str(log.write.call_args_list))
        writers.metric_write(0, 1, 1, b"1\n")
        self.assertEqual((metric / "step_1/rank_0/metric.jsonl").read_bytes(), b"1\n")
        with self.assertRaises(FileExistsError):
            self.outputs(traces=trace).prepare(0)
        with self.assertRaises(FileExistsError):
            self.outputs(trace, metric).prepare(0)
        conflict.unlink()
        self.assertTrue(writers.prepare(0))
        writers.trace_write(0, 1, 1, lambda write: write(b"ok"))
        self.assertTrue((trace / "step_1/rank_0_run_1/trace.json.gz").is_file())

    def test_concurrent_runs_cannot_claim_the_same_rank_directory(self):
        outputs = [self.outputs(self.root, self.root) for _ in range(2)]

        def run(index):
            writers = outputs[index]
            writers.prepare(9)
            writers.metric_write(9, 1, 1, f"{index}\n".encode())
            writers.trace_write(9, 1, 1, lambda write: write(str(index).encode()))

        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(run, range(2)))
        self.assertEqual({p.name for p in (self.root / "step_1").iterdir()}, {"rank_9", "rank_9_run_1"})
        values = set()
        for directory in self.root.glob("step_1/rank_*"):
            value = gzip.decompress((directory / "trace.json.gz").read_bytes())
            self.assertEqual((directory / "metric.jsonl").read_bytes(), value + b"\n")
            values.add(value)
        self.assertEqual(values, {b"0", b"1"})

    def test_retention_is_per_rank_and_per_run(self):
        for compress in (False, True):
            for keep in (0, 2):
                root = self.root / f"{compress}-{keep}"
                writers = self.outputs(traces=root, keep=keep, compress=compress)
                writers.prepare(0)
                writers.trace_write(0, 1, 1, lambda write: write(b"{}"))
                writers.prepare(1)
                for step in (1, 2, 3):
                    writers.trace_write(1, step, step, lambda write: write(b"{}"))
                filename = "trace.json.gz" if compress else "trace.json"
                self.assertTrue((root / "step_1/rank_0" / filename).exists())
                steps = (2, 3) if keep else (1, 2, 3)
                self.assertEqual(set(root.glob("step_*/rank_1")), {root / f"step_{s}/rank_1" for s in steps})
                for step in (2, 3):
                    writers.trace_write(0, step, step, lambda write: write(b"{}"))
                self.assertEqual((root / "step_1").exists(), not keep)

    def test_late_rank_retries_if_peer_prunes_step_during_directory_creation(self):
        writers = self.outputs(traces=self.root, keep=1)
        for rank in (0, 1):
            writers.prepare(rank)
        writers.trace_write(0, 1, 1, lambda write: write(b"0"))
        target = self.root / "step_1/rank_1"
        mkdir = Path.mkdir

        def prune_before_mkdir(path, *args, **kwargs):
            if path == target and (self.root / "step_1/rank_0").exists():
                writers.trace_write(0, 2, 2, lambda write: write(b"2"))
                self.assertFalse(path.parent.exists())
            return mkdir(path, *args, **kwargs)

        with mock.patch.object(Path, "mkdir", prune_before_mkdir):
            writers.trace_write(1, 1, 1, lambda write: write(b"1"))
        self.assertEqual(gzip.decompress((target / "trace.json.gz").read_bytes()), b"1")

    def test_concurrent_step_removal_does_not_stop_subsequent_exports(self):
        writers = self.outputs(traces=self.root, keep=1)
        writers.prepare(0)
        writers.trace_write(0, 1, 1, lambda write: write(b"1"))
        rmdir = Path.rmdir

        def peer_removes_step(path):
            rmdir(path)
            if path == self.root / "step_1":
                raise PermissionError("another rank is removing this step")

        with mock.patch.object(Path, "rmdir", peer_removes_step):
            writers.trace_write(0, 2, 2, lambda write: write(b"2"))
        writers.trace_write(0, 3, 3, lambda write: write(b"3"))
        self.assertEqual(list(self.root.glob("step_*")), [self.root / "step_3"])
        self.assertEqual(gzip.decompress((self.root / "step_3/rank_0/trace.json.gz").read_bytes()), b"3")

    def test_pruning_preserves_unrelated_files_and_previous_runs(self):
        writers = self.outputs(traces=self.root, keep=1, compress=False)
        writers.prepare(0)
        writers.trace_write(0, 1, 1, lambda write: write(b"old"))
        writers.prepare(0)
        writers.trace_write(0, 1, 1, lambda write: write(b"new"))
        extra = self.root / "step_1/rank_0_run_1/notes"
        extra.touch()
        writers.trace_write(0, 2, 2, lambda write: write(b"latest"))
        self.assertTrue(extra.exists())
        self.assertFalse((extra.parent / "trace.json").exists())
        self.assertEqual((self.root / "step_1/rank_0/trace.json").read_bytes(), b"old")
        self.assertEqual((self.root / "step_2/rank_0_run_1/trace.json").read_bytes(), b"latest")

    def test_failed_and_duplicate_traces_never_publish_partial_or_replace_existing_files(self):
        for compress in (False, True):
            root = self.root / str(compress)
            writers = self.outputs(traces=root, compress=compress)
            writers.prepare(0)
            directory = root / "step_1_10/rank_0"
            path = directory / ("trace.json.gz" if compress else "trace.json")

            def fail(write):
                write(b"partial")
                self.assertFalse(path.exists())
                raise OSError("render failed")

            with self.assertRaisesRegex(OSError, "render failed"):
                writers.trace_write(0, 1, 10, fail)
            self.assertFalse(directory.parent.exists())
            writers.trace_write(0, 1, 10, lambda write: write(b"original"))
            with self.assertRaises(FileExistsError):
                writers.trace_write(0, 1, 10, lambda write: write(b"duplicate"))
            self.assertEqual(list(directory.iterdir()), [path])
            self.assertEqual(gzip.decompress(path.read_bytes()) if compress else path.read_bytes(), b"original")
