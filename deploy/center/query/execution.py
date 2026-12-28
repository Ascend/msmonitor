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
from collections import OrderedDict, deque
from concurrent.futures import Future, ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from functools import lru_cache
from multiprocessing import current_process, get_context, parent_process
from pathlib import Path
from threading import Condition, Lock, Thread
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
    # Use physical memory as the budget on hosts without a cgroup memory limit.
    memory = os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
    try:
        limit = Path("/sys/fs/cgroup/memory.max").read_text(encoding="ascii").strip()
        if limit != "max":
            memory = min(memory, int(limit))
    except (OSError, ValueError) as error:
        logging.debug("Could not read cgroup memory limit: %s", error)
    return min(cpus, max(1, (memory // (1024 * 1024) - 384) // 192))


def run_partition(worker, url, args):
    return worker(Prometheus(url), *args)


def watch_parent():
    # A killed query server cannot shut down its pool. Its workers otherwise
    # keep the queue open and retain their last working sets across restarts.
    def exit_with_parent():
        parent_process().join()
        os._exit(0)

    Thread(target=exit_with_parent, daemon=True).start()


class _FairSlots:
    """Bound submitted partitions across queries. Each producer queues one ticket at a time."""

    def __init__(self, capacity):
        self.free = capacity
        self.waiters = deque()
        self.condition = Condition()

    def acquire(self):
        ticket = object()
        with self.condition:
            self.waiters.append(ticket)
            try:
                self.condition.wait_for(lambda: self.free and self.waiters[0] is ticket)
                self.free -= 1
            finally:
                self.waiters.remove(ticket)
                if self.free:
                    self.condition.notify_all()

    def release(self, _future=None):
        with self.condition:
            self.free += 1
            self.condition.notify_all()


class RankWorkers:
    def __init__(self, prom):
        self.prom = prom
        self.pool = None
        self.pool_lock = Lock()
        self.slots = None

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
                self.slots = _FairSlots(workers)
            pool, slots = self.pool, self.slots
        pending = deque()
        try:
            # Refill on completion, preserving merge order and bounding buffered results.
            for args in batches:
                slots.acquire()
                try:
                    future = pool.submit(run_partition, worker, self.prom.url, args)
                except BaseException:
                    slots.release()
                    raise
                future.add_done_callback(slots.release)
                pending.append(future)
                while pending and (len(pending) >= 2 * workers or pending[0].done()):
                    yield pending.popleft().result()
            while pending:
                yield pending.popleft().result()
        except BrokenProcessPool:
            with self.pool_lock:
                if self.pool is pool:
                    self.pool = None
                    pool.shutdown(wait=False, cancel_futures=True)
            raise
        finally:
            for future in pending:
                future.cancel()

    def close(self):
        with self.pool_lock:
            pool, self.pool = self.pool, None
        if pool is not None:
            pool.shutdown()
