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
import time
import unittest
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch

with patch.object(sys, "path", [str(Path(__file__).resolve().parents[3] / "deploy/center"), *sys.path]):
    from query.execution import RankWorkers, worker_count
    from query.prometheus import Prometheus


class RankWorkerTest(unittest.TestCase):
    def count_for(self, files, physical=(2**27, 4096)):
        def read(path, encoding):
            if path == Path("/proc/self/cgroup"):
                return files.get("membership", "0::/")
            key = path.relative_to("/sys/fs/cgroup").as_posix()
            if key not in files:
                raise FileNotFoundError(key)
            return files[key]

        worker_count.cache_clear()
        self.addCleanup(worker_count.cache_clear)
        with (
            patch("os.sched_getaffinity", return_value=set(range(256)), create=True),
            patch("os.sysconf", side_effect=physical, create=True),
            patch.object(Path, "read_text", read),
        ):
            return worker_count()

    def test_worker_resource_limits(self):
        files = {"cpu.max": "max 100000", "memory.max": "max"}
        self.assertEqual(self.count_for(files), 256)
        self.assertEqual(self.count_for({**files, "cpu.max": "1200000 100000"}), 12)
        self.assertEqual(self.count_for({**files, "memory.max": str(1024**3)}), 3)
        self.assertEqual(self.count_for({**files, "memory.max": str(256 * 1024**2)}), 1)

    def test_v1_quotas_and_unlimited_sentinels(self):
        memory = "memory/memory.limit_in_bytes"
        for controller in ("cpu", "cpu,cpuacct", "cpuacct,cpu"):
            quota = controller + "/cpu.cfs_quota_us"
            files = {quota: "1600000", controller + "/cpu.cfs_period_us": "100000", memory: str(16 * 1024**3)}
            self.assertEqual(self.count_for(files), 16)
            self.assertEqual(self.count_for({**files, quota: "-1"}), 83)
            self.assertEqual(self.count_for({**files, quota: "-1", memory: "9223372036854771712"}), 256)

    def test_inherited_limits_apply_to_nested_cgroups(self):
        files = {
            "membership": "0::/user.slice/session",
            "user.slice/cpu.max": "1200000 100000",
            "user.slice/memory.max": str(1024**3),
            "user.slice/session/memory.max": "max",
        }
        self.assertEqual(self.count_for(files), 3)
        files = {
            "membership": "3:cpu,cpuacct:/docker/job\n2:memory:/docker/job",
            "cpu/docker/cpu.cfs_quota_us": "400000",
            "cpu/docker/cpu.cfs_period_us": "100000",
            "memory/docker/job/memory.limit_in_bytes": str(16 * 1024**3),
        }
        self.assertEqual(self.count_for(files), 4)

    def test_unknown_physical_memory_preserves_container_budget(self):
        files = {"cpu.max": "max 100000", "memory.max": str(4 * 1024**3)}
        for physical in (AttributeError(), OSError(), ValueError(), (-1, 4096), (1024, 0)):
            self.assertEqual(self.count_for(files, physical), 19)
        with self.assertLogs(level="WARNING"):
            self.assertEqual(self.count_for({"cpu.max": "max 100000", "memory.max": "max"}, ValueError()), 8)

    def test_unreadable_limits_keep_lower_known_bounds(self):
        with self.assertLogs(level="WARNING"):
            self.assertEqual(self.count_for({}), 8)
            self.assertEqual(self.count_for({"memory.max": str(1024**3)}), 3)
            self.assertEqual(self.count_for({"cpu.max": "200000 100000"}), 2)
            self.assertEqual(self.count_for({"cpu.max": "broken", "memory.max": "broken"}), 8)

    def test_close_cancels_queued_work_and_running_task_releases_its_slot_later(self):
        workers = RankWorkers(Prometheus())
        first, running, queued = Future(), Future(), Future()
        running.set_running_or_notify_cancel()

        def batches():
            yield (1,)
            yield (2,)
            first.set_result(1)
            yield (3,)

        with (
            patch("query.execution.worker_count", return_value=3),
            patch("query.execution.ProcessPoolExecutor") as pool,
        ):
            pool.return_value.submit.side_effect = [first, running, queued]
            stream = workers.map(int, batches())
            self.assertEqual(next(stream), 1)
            stream.close()
            self.assertTrue(queued.cancelled())
            self.assertEqual(workers.slots.free, 2)
            running.set_result(2)
            self.assertEqual(workers.slots.free, 3)

    def test_late_broken_pool_failure_does_not_reset_replacement(self):
        workers = RankWorkers(Prometheus())
        old, new = Mock(), Mock()
        first, late, replacement = Future(), Future(), Future()

        def batches():
            yield (1,)
            first.set_result(1)
            yield (2,)

        old.submit.side_effect = [first, late, BrokenProcessPool()]
        new.submit.return_value = replacement
        with (
            patch("query.execution.worker_count", return_value=2),
            patch("query.execution.ProcessPoolExecutor", side_effect=[old, new]),
        ):
            stream = workers.map(int, batches())
            self.assertEqual(next(stream), 1)
            old_slots = workers.slots
            with self.assertRaises(BrokenProcessPool):
                list(workers.map(int, [(3,)]))
            self.assertEqual(old_slots.free, 1)
            replacement.set_result(4)
            self.assertEqual(list(workers.map(int, [(4,)])), [4])
            self.assertIsNot(workers.slots, old_slots)
            late.set_exception(BrokenProcessPool())
            with self.assertRaises(BrokenProcessPool):
                next(stream)
            self.assertEqual(old_slots.free, 2)
            self.assertEqual(workers.slots.free, 2)
            self.assertIs(workers.pool, new)
            old.shutdown.assert_called_once_with(wait=False, cancel_futures=True)
            new.shutdown.assert_not_called()

    def test_busy_query_yields_slots_and_preserves_result_order(self):
        workers = RankWorkers(Prometheus())
        release_first = Event()
        release_rest = Event()
        second_started = Event()
        short_started = Event()
        order = []

        def work(_prom, item):
            order.append(item)
            if item == "short":
                short_started.set()
            else:
                if item == 1:
                    second_started.set()
                self.assertTrue((release_first if item == 0 else release_rest).wait(5))
            return item

        def run(items):
            return list(workers.map(work, ((item,) for item in items)))

        def wait_for_queue(size):
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                with workers.slots.condition:
                    if len(workers.slots.waiters) == size:
                        return
                time.sleep(0.005)
            self.fail("queries did not enter the admission queue")

        with (
            patch("query.execution.worker_count", return_value=2),
            ThreadPoolExecutor(2) as pool,
            patch("query.execution.ProcessPoolExecutor", return_value=pool),
            ThreadPoolExecutor(2) as clients,
        ):
            try:
                large = clients.submit(run, range(12))
                self.assertTrue(second_started.wait(3))
                wait_for_queue(1)
                short = clients.submit(run, ["short"])
                wait_for_queue(2)
                release_rest.set()
                self.assertTrue(short_started.wait(3))
                self.assertEqual(short.result(timeout=3), ["short"])
                self.assertFalse(large.done())
            finally:
                release_first.set()
                release_rest.set()
            self.assertEqual(large.result(timeout=3), list(range(12)))
            # One large-query ticket was ahead of the short request. Later tickets cannot pass it.
            self.assertEqual(order[2:4], [2, "short"])
            workers.close()

    def test_worker_failure_returns_capacity_to_next_query(self):
        workers = RankWorkers(Prometheus())

        def work(_prom, item):
            if item < 0:
                raise ValueError("failed partition")
            return item

        with (
            patch("query.execution.worker_count", return_value=2),
            ThreadPoolExecutor(2) as pool,
            patch("query.execution.ProcessPoolExecutor", return_value=pool),
        ):
            with self.assertRaisesRegex(ValueError, "failed partition"):
                list(workers.map(work, [(-1,), (2,), (3,)]))
            self.assertEqual(list(workers.map(work, [(4,), (5,)])), [4, 5])
            workers.close()
            self.assertEqual(workers.slots.free, 2)
