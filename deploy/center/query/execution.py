# Copyright (c) 2026 Huawei Technologies Co.,Ltd.
# MindStudio is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Bounded rank workers and in-memory results shared across all three query levels."""

import logging
import os
import sys
from collections import OrderedDict
from concurrent.futures import Future, ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from functools import lru_cache
from itertools import islice, repeat
from multiprocessing import current_process, get_context, parent_process
from pathlib import Path
from threading import Lock, Thread
from time import monotonic, time

from .prometheus import Prometheus


class ResultCache:
    """Share in-flight work; keep only small completed query results, never raw matrices."""

    def __init__(self, limit):
        self.entries = OrderedDict()
        self.pending = {}
        self.limit = limit
        self.lock = Lock()

    def get(self, key, ttl, load):
        with self.lock:
            if key in self.entries:
                expires, value = self.entries[key]
                if monotonic() < expires:
                    self.entries.move_to_end(key)
                    return value
                del self.entries[key]
            future = self.pending.get(key)
            owner = future is None
            if owner:
                future = self.pending[key] = Future()
        if not owner:
            return future.result()
        try:
            value = load()
        except BaseException as error:
            with self.lock:
                future.set_exception(error)
                del self.pending[key]
            raise
        with self.lock:
            self.entries[key] = monotonic() + ttl, value
            while len(self.entries) > self.limit:
                self.entries.popitem(last=False)
            future.set_result(value)
            del self.pending[key]
        return value


def cache_ttl(end, live_ttl=10):
    return 120 if end < time() * 1000 - 120_000 else live_ttl


@lru_cache(maxsize=1)
def worker_count():
    # Interactive scripts and daemon processes cannot spawn an importable child.
    if current_process().daemon or getattr(sys.modules["__main__"], "__file__", None) == "<stdin>":
        return 1
    cpus = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count() or 1
    try:
        quota, period = Path("/sys/fs/cgroup/cpu.max").read_text(encoding="ascii").split()
        if quota != "max":
            cpus = min(cpus, max(1, int(quota) // int(period)))
    except (OSError, ValueError) as error:
        logging.debug("Could not read cgroup cpu limit: %s", error)
    try:
        # Keep room for the HTTP process and sibling services in small center containers.
        limit = int(Path("/sys/fs/cgroup/memory.max").read_text(encoding="ascii"))
        cpus = min(cpus, max(1, (limit // (1024 * 1024) - 384) // 192))
    except (OSError, ValueError) as error:
        logging.debug("Could not read cgroup memory limit: %s", error)
    return min(8, cpus)


def run_partition(worker, url, args):
    return worker(Prometheus(url), *args)


def watch_parent():
    # A killed query server cannot shut down its pool. Its workers otherwise
    # keep the queue open and retain their last working sets across restarts.
    def exit_with_parent():
        parent_process().join()
        os._exit(0)

    Thread(target=exit_with_parent, daemon=True).start()


class RankWorkers:
    def __init__(self, prom):
        self.prom = prom
        self.pool = None
        self.pool_lock = Lock()

    def map(self, worker, batches, *, parallel=True):
        batches = iter(batches)
        workers = worker_count() if parallel and isinstance(self.prom, Prometheus) else 1
        if workers == 1:
            for args in batches:
                yield worker(self.prom, *args)
            return
        with self.pool_lock:
            if self.pool is None:
                self.pool = ProcessPoolExecutor(
                    max_workers=workers, mp_context=get_context("spawn"), initializer=watch_parent
                )
            pool = self.pool
        try:
            # Executor.map on Python 3.12 submits its whole input eagerly.
            while window := tuple(islice(batches, 2 * workers)):
                yield from pool.map(run_partition, repeat(worker), repeat(self.prom.url), window)
        except BrokenProcessPool:
            with self.pool_lock:
                if self.pool is pool:
                    self.pool = None
                    pool.shutdown(wait=False, cancel_futures=True)
            raise

    def close(self):
        with self.pool_lock:
            pool, self.pool = self.pool, None
        if pool is not None:
            pool.shutdown()
