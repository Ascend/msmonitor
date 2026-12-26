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
import shutil
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "plugin"))

from msmonitor_cli.output import RankOutputs

STAMP = "20250102030405999"
NEXT_STAMP = "20250102030406000"


class LocalOutputTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        # Freeze local time at the last millisecond of a second to exercise name collisions.
        seconds = int(time.mktime((2025, 1, 2, 3, 4, 5, -1, -1, -1)))
        clock = mock.patch("msmonitor_cli.output.time.time_ns", return_value=seconds * 10**9 + 999_000_000)
        self.now = clock.start()
        self.addCleanup(clock.stop)

    def outputs(self, metrics=None, traces=None, keep=2, compress=True):
        return RankOutputs(metrics, traces, keep, compress)

    def test_rank_workers_never_wait_for_peers_to_compress_or_publish(self):
        writers = self.outputs(self.root, self.root)
        gate = threading.Barrier(2, timeout=10)

        def produce(rank):
            writers.metric_write(rank, 1, 10, f"{rank}\n".encode())

            def render(write):
                write(b'{"rank":')
                gate.wait()
                write(f"{rank}}}".encode())

            writers.trace_write(rank, 1, 10, render)

        for rank in range(2):
            self.assertTrue(writers.prepare(rank, 42))
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(produce, range(2)))
        directory = self.root / "step_1_10"
        self.assertEqual(list(self.root.iterdir()), [directory])
        self.assertEqual(len(list(directory.iterdir())), 4)
        for rank in range(2):
            trace = directory / f"msmonitor_trace_42_{STAMP}_{rank}.json.gz"
            metric = directory / f"msmonitor_metric_42_{STAMP}_{rank}.jsonl"
            self.assertEqual(json.loads(gzip.decompress(trace.read_bytes())), {"rank": rank})
            self.assertEqual(metric.read_bytes(), f"{rank}\n".encode())

    def test_metric_ranges_are_published_as_plain_jsonl_regardless_of_trace_compression(self):
        for compress in (False, True):
            root = self.root / str(compress)
            writers = self.outputs(metrics=root, compress=compress)
            self.assertFalse(writers.prepare(0, 42))
            for first, last in ((37, 46), (47, 56), (57, 59)):
                payload = b"".join(f"{step}\n".encode() for step in range(first, last + 1))
                writers.metric_write(0, first, last, payload)
                (path,) = (root / f"step_{first}_{last}").iterdir()
                self.assertRegex(path.name, r"^msmonitor_metric_42_\d{17}_0\.jsonl$")
                self.assertEqual(path.read_bytes(), payload)
            self.assertEqual({p.name for p in root.iterdir()}, {"step_37_46", "step_47_56", "step_57_59"})

    def test_independent_metric_ranges_can_have_gaps_or_a_single_step(self):
        writers = self.outputs(metrics=self.root)
        for rank in (0, 1):
            writers.prepare(rank, 42 + rank)
        writers.metric_write(0, 0, 0, b"0\n")
        writers.metric_write(0, 20, 21, b"20\n21\n")
        writers.metric_write(1, 0, 20, b"0\n20\n")
        self.assertEqual((self.root / f"step_0/msmonitor_metric_42_{STAMP}_0.jsonl").read_bytes(), b"0\n")
        self.assertEqual((self.root / f"step_20_21/msmonitor_metric_42_{NEXT_STAMP}_0.jsonl").read_bytes(), b"20\n21\n")
        self.assertEqual((self.root / f"step_0_20/msmonitor_metric_43_{STAMP}_1.jsonl").read_bytes(), b"0\n20\n")

    def test_trace_rotation_keeps_metrics_in_shared_step_directories(self):
        writers = self.outputs(self.root, self.root, keep=1)
        writers.prepare(0, 42)
        writers.trace_write(0, 1, 2, lambda write: write(b"first"))
        writers.metric_write(0, 1, 2, b"1\n2\n")
        writers.metric_write(0, 3, 4, b"3\n4\n")
        writers.trace_write(0, 3, 4, lambda write: write(b"last"))
        first = self.root / "step_1_2"
        (metric,) = first.iterdir()
        self.assertEqual(metric.name, f"msmonitor_metric_42_{STAMP}_0.jsonl")
        self.assertEqual(metric.read_bytes(), b"1\n2\n")
        last = self.root / "step_3_4"
        self.assertEqual((last / f"msmonitor_metric_42_{NEXT_STAMP}_0.jsonl").read_bytes(), b"3\n4\n")
        trace = last / f"msmonitor_trace_42_{NEXT_STAMP}_0.json.gz"
        self.assertEqual(gzip.decompress(trace.read_bytes()), b"last")

    def test_collisions_do_not_overwrite_or_render_twice(self):
        writers = self.outputs(self.root, self.root, compress=False)
        writers.prepare(0, 42)
        step = self.root / "step_1_2"
        step.mkdir()
        old_metric = step / f"msmonitor_metric_42_{STAMP}_0.jsonl"
        old_trace = step / f"msmonitor_trace_42_{STAMP}_0.json"
        old_metric.write_bytes(b"old\n")
        old_trace.write_bytes(b"old")
        render = mock.Mock(side_effect=lambda write: write(b"new"))
        writers.trace_write(0, 1, 2, render)
        writers.metric_write(0, 1, 2, b"new\n")
        render.assert_called_once()
        self.assertEqual(old_metric.read_bytes(), b"old\n")
        self.assertEqual(old_trace.read_bytes(), b"old")
        self.assertEqual((step / f"msmonitor_metric_42_{NEXT_STAMP}_0.jsonl").read_bytes(), b"new\n")
        self.assertEqual((step / f"msmonitor_trace_42_{NEXT_STAMP}_0.json").read_bytes(), b"new")
        self.assertEqual(len(list(step.iterdir())), 4)

    def test_name_collision_survives_concurrent_removal(self):
        writers = self.outputs(metrics=self.root)
        writers.prepare(0, 42)
        create = open

        def collide(path, *args, **kwargs):
            if path.name == f"msmonitor_metric_42_{STAMP}_0.jsonl":
                # Another worker removed the colliding file before we could inspect it.
                raise FileExistsError(path)
            return create(path, *args, **kwargs)

        with mock.patch("builtins.open", collide):
            writers.metric_write(0, 1, 1, b"1\n")
        (path,) = (self.root / "step_1").iterdir()
        self.assertEqual(path.name, f"msmonitor_metric_42_{NEXT_STAMP}_0.jsonl")
        self.assertEqual(path.read_bytes(), b"1\n")

    def test_step_path_occupied_by_file_is_not_a_name_collision(self):
        writers = self.outputs(metrics=self.root)
        writers.prepare(0, 42)
        step = self.root / "step_1"
        step.write_bytes(b"existing")
        with self.assertRaises(FileExistsError):
            writers.metric_write(0, 1, 1, b"1\n")
        self.assertEqual(step.read_bytes(), b"existing")

    def test_publication_retries_if_trace_prunes_the_shared_step_before_open(self):
        create = open
        for metric in (False, True):
            root = self.root / str(metric)
            writers = self.outputs(root, root, keep=1)
            writers.prepare(0, 42)
            writers.prepare(1, 43)
            writers.trace_write(0, 1, 1, lambda write: write(b"first"))
            shared = root / "step_1"

            def prune_before_open(path, mode, shared=shared, writers=writers, **kwargs):
                if path.parent == shared and any(shared.glob("msmonitor_trace_*")):
                    writers.trace_write(0, 2, 2, lambda write: write(b"second"))
                    self.assertFalse(shared.exists())
                return create(path, mode, **kwargs)

            with mock.patch("builtins.open", prune_before_open):
                if metric:
                    writers.metric_write(0, 1, 1, b"1\n")
                else:
                    writers.trace_write(1, 1, 1, lambda write: write(b"1"))
            self.assertTrue((root / f"step_2/msmonitor_trace_42_{NEXT_STAMP}_0.json.gz").is_file())
            (path,) = shared.iterdir()
            if metric:
                self.assertEqual(path.read_bytes(), b"1\n")
            else:
                self.assertEqual(gzip.decompress(path.read_bytes()), b"1")

    def test_export_root_symlink_rejected_before_writing(self):
        root = self.root / "linked"
        root.mkdir()
        writers = self.outputs(metrics=root)
        with (
            mock.patch.object(Path, "is_symlink", lambda path: path == root),
            self.assertRaisesRegex(OSError, "symbolic link"),
        ):
            writers.prepare(0, 42)
        self.assertEqual(list(root.iterdir()), [])

    def test_step_symlink_rejected_for_both_outputs(self):
        target = self.root / "target"
        target.mkdir()
        try:
            (self.root / "step_1").symlink_to(target, target_is_directory=True)
        except OSError as error:
            if getattr(error, "winerror", None) != 1314:
                raise
            # Windows may deny symlink creation. Still exercise both writers' rejection paths.
            check = mock.patch.object(Path, "is_symlink", lambda path: path == self.root / "step_1")
            check.start()
            self.addCleanup(check.stop)
        writers = self.outputs(self.root, self.root)
        writers.prepare(0, 42)
        with self.assertRaisesRegex(OSError, "symbolic link"):
            writers.metric_write(0, 1, 1, b"1\n")
        with self.assertRaisesRegex(OSError, "symbolic link"):
            writers.trace_write(0, 1, 1, lambda write: write(b"1"))
        self.assertEqual(list(target.iterdir()), [])

    def test_each_window_writes_once_to_its_final_path(self):
        create = open
        opened = []

        @contextmanager
        def observe(path, mode, **kwargs):
            self.assertEqual(mode, "xb")
            with create(path, mode, **kwargs) as stream:
                stream.write = mock.Mock(wraps=stream.write)
                opened.append(stream)
                yield stream

        for compress in (False, True):
            directory = self.root / str(compress)
            writers = self.outputs(directory, directory, compress=compress)
            writers.prepare(0, 42)
            step = directory / "step_1_2"
            metric = step / f"msmonitor_metric_42_{STAMP}_0.jsonl"
            trace = step / f"msmonitor_trace_42_{STAMP}_0.json{'.gz' if compress else ''}"

            def render(write, target=trace):
                write(b"first")
                self.assertFalse(target.exists())
                write(b"last")

            opened.clear()
            with (
                mock.patch("builtins.open", observe),
                mock.patch("os.link", side_effect=AssertionError),
                mock.patch("os.rename", side_effect=AssertionError),
                mock.patch("os.replace", side_effect=AssertionError),
                mock.patch.object(tempfile, "NamedTemporaryFile", side_effect=AssertionError),
            ):
                writers.metric_write(0, 1, 2, b"1\n2\n")
                writers.trace_write(0, 1, 2, render)
            self.assertEqual([Path(stream.name) for stream in opened], [metric, trace])
            for stream in opened:
                stream.write.assert_called_once()
                self.assertTrue(stream.closed)
            self.assertEqual(metric.read_bytes(), b"1\n2\n")
            self.assertEqual(gzip.decompress(trace.read_bytes()) if compress else trace.read_bytes(), b"firstlast")

    def test_short_write_removes_only_the_failed_file(self):
        writers = self.outputs(self.root, self.root)
        writers.prepare(0, 42)
        writers.metric_write(0, 1, 2, b"1\n2\n")
        create = open

        @contextmanager
        def short_write(*args, **kwargs):
            with create(*args, **kwargs) as stream:
                write = stream.write
                stream.write = lambda data: write(data[:1])
                yield stream

        with mock.patch("builtins.open", short_write):
            with self.assertRaisesRegex(OSError, "short write"):
                writers.metric_write(0, 3, 4, b"3\n4\n")
            with self.assertRaisesRegex(OSError, "short write"):
                writers.trace_write(0, 1, 2, lambda write: write(b"trace"))
        self.assertFalse((self.root / "step_3_4").exists())
        (metric,) = (self.root / "step_1_2").iterdir()
        self.assertEqual(metric.read_bytes(), b"1\n2\n")

    def test_close_error_removes_file_and_propagates(self):
        writers = self.outputs(metrics=self.root)
        writers.prepare(0, 42)
        create = open

        @contextmanager
        def fail_close(*args, **kwargs):
            with create(*args, **kwargs) as stream:
                yield stream
            raise OSError("close failed")

        with mock.patch("builtins.open", fail_close), self.assertRaisesRegex(OSError, "close failed"):
            writers.metric_write(0, 1, 2, b"1\n2\n")
        self.assertFalse((self.root / "step_1_2").exists())

    def test_cleanup_error_warns_without_masking_write_error(self):
        writers = self.outputs(metrics=self.root)
        writers.prepare(0, 42)
        path = self.root / f"step_1/msmonitor_metric_42_{STAMP}_0.jsonl"
        write_error = OSError("write failed")
        create = mock.mock_open()
        create.return_value.write.side_effect = write_error
        with (
            mock.patch("builtins.open", create),
            mock.patch.object(Path, "unlink", side_effect=PermissionError("unlink denied")),
            self.assertLogs("msmonitor_cli.output", level="WARNING") as log,
            self.assertRaises(OSError) as raised,
        ):
            writers.metric_write(0, 1, 1, b"1\n")
        self.assertIs(raised.exception, write_error)
        self.assertIn(str(path), log.output[0])
        self.assertIn("unlink denied", log.output[0])

    def test_missing_file_during_cleanup_does_not_warn(self):
        writers = self.outputs(traces=self.root)
        writers.prepare(0, 42)
        create = mock.mock_open()
        create.return_value.write.side_effect = OSError("write failed")
        with (
            mock.patch("builtins.open", create),
            self.assertNoLogs("msmonitor_cli.output", level="WARNING"),
            self.assertRaisesRegex(OSError, "write failed"),
        ):
            writers.trace_write(0, 1, 1, lambda write: write(b"trace"))
        self.assertFalse((self.root / "step_1").exists())

    def test_pid_change_uses_source_pid_in_both_roots(self):
        metric, trace = self.root / "metrics", self.root / "traces"
        writers = self.outputs(metric, trace)
        for pid in (42, 52):
            writers.prepare(3, pid)
            writers.metric_write(3, 1, 1, f"{pid}\n".encode())
            writers.trace_write(3, 1, 1, lambda write, pid=pid: write(str(pid).encode()))
        for pid in (42, 52):
            path = metric / f"step_1/msmonitor_metric_{pid}_{STAMP}_3.jsonl"
            self.assertEqual(path.read_bytes(), f"{pid}\n".encode())
            path = trace / f"step_1/msmonitor_trace_{pid}_{STAMP}_3.json.gz"
            self.assertEqual(gzip.decompress(path.read_bytes()), str(pid).encode())

    def test_clock_regression_advances_only_the_affected_writer(self):
        writers = self.outputs(self.root, self.root, compress=False)
        writers.prepare(0, 42)
        writers.metric_write(0, 1, 1, b"1\n")
        self.now.return_value -= 1_000_000_000
        writers.metric_write(0, 2, 2, b"2\n")
        writers.trace_write(0, 2, 2, lambda write: write(b"trace"))
        directory = self.root / "step_2"
        self.assertEqual((directory / f"msmonitor_metric_42_{NEXT_STAMP}_0.jsonl").read_bytes(), b"2\n")
        self.assertEqual((directory / "msmonitor_trace_42_20250102030404999_0.json").read_bytes(), b"trace")

    def test_trace_setup_failure_does_not_suppress_local_or_remote_metrics(self):
        metric, trace = self.root / "metrics", self.root / "traces"
        trace.touch()
        writers = self.outputs(metric, trace)
        remote = RankOutputs(None, trace, 1, True, remote_metric=True)
        with self.assertLogs(level="ERROR") as log:
            self.assertFalse(writers.prepare(0, 42))
            self.assertFalse(remote.prepare(1, 43))
        self.assertIn("Trace disabled", "\n".join(log.output))
        writers.metric_write(0, 1, 1, b"1\n")
        self.assertEqual((metric / f"step_1/msmonitor_metric_42_{STAMP}_0.jsonl").read_bytes(), b"1\n")
        with self.assertRaises(FileExistsError):
            self.outputs(traces=trace).prepare(0, 42)
        with self.assertRaises(FileExistsError):
            self.outputs(trace, metric).prepare(0, 42)
        trace.unlink()
        self.assertTrue(writers.prepare(0, 42))
        writers.trace_write(0, 1, 1, lambda write: write(b"ok"))
        self.assertTrue((trace / f"step_1/msmonitor_trace_42_{STAMP}_0.json.gz").is_file())

    def test_concurrent_runs_with_identical_pid_rank_and_time_keep_both_results(self):
        def run(index):
            writers = self.outputs(self.root, self.root)
            writers.prepare(9, 42)
            writers.metric_write(9, 1, 1, f"{index}\n".encode())
            writers.trace_write(9, 1, 1, lambda write: write(str(index).encode()))

        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(run, range(2)))
        step = self.root / "step_1"
        self.assertEqual(len(list(step.iterdir())), 4)
        metrics = {p.read_bytes() for p in step.glob("msmonitor_metric_42_*_9.jsonl")}
        traces = {gzip.decompress(p.read_bytes()) for p in step.glob("msmonitor_trace_42_*_9.json.gz")}
        self.assertEqual(metrics, {b"0\n", b"1\n"})
        self.assertEqual(traces, {b"0", b"1"})

    def test_retention_is_per_rank_and_per_run(self):
        for compress in (False, True):
            for keep in (0, 2):
                root = self.root / f"{compress}-{keep}"
                writers = self.outputs(traces=root, keep=keep, compress=compress)
                writers.prepare(0, 42)
                writers.trace_write(0, 1, 1, lambda write: write(b"{}"))
                writers.prepare(1, 43)
                for step in (1, 2, 3):
                    writers.trace_write(1, step, step, lambda write: write(b"{}"))
                suffix = ".json.gz" if compress else ".json"
                self.assertTrue((root / f"step_1/msmonitor_trace_42_{STAMP}_0{suffix}").exists())
                steps = (2, 3) if keep else (1, 2, 3)
                files = root.glob(f"step_*/msmonitor_trace_43_*_1{suffix}")
                self.assertEqual({p.parent for p in files}, {root / f"step_{s}" for s in steps})
                for step in (2, 3):
                    writers.trace_write(0, step, step, lambda write: write(b"{}"))
                self.assertEqual((root / "step_1").exists(), not keep)

    def test_concurrent_step_removal_does_not_stop_subsequent_exports(self):
        writers = self.outputs(traces=self.root, keep=1)
        writers.prepare(0, 42)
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
        (path,) = (self.root / "step_3").iterdir()
        self.assertEqual(gzip.decompress(path.read_bytes()), b"3")

    def test_pruning_preserves_unrelated_files_and_previous_runs(self):
        writers = self.outputs(traces=self.root, keep=1, compress=False)
        writers.prepare(0, 42)
        writers.trace_write(0, 1, 1, lambda write: write(b"old"))
        writers.prepare(0, 42)
        writers.trace_write(0, 1, 1, lambda write: write(b"new"))
        extra = self.root / "step_1/notes"
        extra.touch()
        writers.trace_write(0, 2, 2, lambda write: write(b"latest"))
        old = extra.parent / f"msmonitor_trace_42_{STAMP}_0.json"
        self.assertEqual(set(extra.parent.iterdir()), {extra, old})
        self.assertEqual(old.read_bytes(), b"old")
        (latest,) = (self.root / "step_2").iterdir()
        self.assertEqual(latest.read_bytes(), b"latest")

    def test_failed_traces_never_publish_partial_or_replace_existing_files(self):
        for compress in (False, True):
            root = self.root / str(compress)
            writers = self.outputs(traces=root, compress=compress)
            writers.prepare(0, 42)
            directory = root / "step_1_10"

            def fail(write, target=directory):
                write(b"partial")
                self.assertFalse(list(target.glob("msmonitor_trace_*")))
                raise OSError("render failed")

            with self.assertRaisesRegex(OSError, "render failed"):
                writers.trace_write(0, 1, 10, fail)
            self.assertFalse(directory.exists())
            writers.trace_write(0, 1, 10, lambda write: write(b"original"))
            with (
                mock.patch("builtins.open", side_effect=PermissionError("cannot create")),
                self.assertRaisesRegex(PermissionError, "cannot create"),
            ):
                writers.trace_write(0, 1, 10, lambda write: write(b"duplicate"))
            (path,) = directory.iterdir()
            self.assertEqual(gzip.decompress(path.read_bytes()) if compress else path.read_bytes(), b"original")
