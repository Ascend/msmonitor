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
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import patch

with patch.object(sys, "path", [str(Path(__file__).resolve().parents[3] / "deploy/center"), *sys.path]):
    from query.execution import RankWorkers, worker_count
    from query.prometheus import Prometheus


class RankWorkerTest(unittest.TestCase):
    def test_worker_resource_limits(self):
        self.addCleanup(worker_count.cache_clear)

        def count_for(cpu, memory):
            worker_count.cache_clear()
            with (
                patch("os.sched_getaffinity", return_value=set(range(256))),
                patch("os.sysconf", side_effect=[2**27, 4096]),
                patch.object(Path, "read_text", side_effect=[cpu, memory]),
            ):
                return worker_count()

        self.assertEqual(count_for("max 100000", "max"), 256)
        self.assertEqual(count_for("1200000 100000", "max"), 12)
        self.assertEqual(count_for("max 100000", str(1024**3)), 3)
        self.assertEqual(count_for("max 100000", str(256 * 1024**2)), 1)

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
