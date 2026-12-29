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


_CGROUP = Path("/sys/fs/cgroup")
_FALLBACK_WORKERS = 8


def _cgroup_dirs():
    # Containers often expose their own cgroup at the mount root. On hosts,
    # controllers can instead be enabled only on an ancestor of our process.
    paths = {}
    try:
        for line in Path("/proc/self/cgroup").read_text(encoding="ascii").splitlines():
            _, controllers, path = line.split(":", 2)
            relative = Path(path.lstrip("/"))
            if ".." not in relative.parts:
                paths.update(dict.fromkeys(controllers.split(","), relative))
    except (OSError, ValueError):
        pass
    return paths


def _limits(paths, controller, reader):
    roots = ("", "memory") if controller == "memory" else ("", "cpu", "cpu,cpuacct", "cpuacct,cpu")
    for root in roots:
        relative = paths.get(controller if root else "", Path())
        for path in (relative, *relative.parents):
            try:
                yield reader(_CGROUP / root / path, not root)
            except (OSError, ValueError):
                continue


def _cpu_limit(directory, unified):
    if unified:
        quota, period = (directory / "cpu.max").read_text(encoding="ascii").split()
        if quota == "max":
            return None
    else:
        quota = (directory / "cpu.cfs_quota_us").read_text(encoding="ascii").strip()
        if quota == "-1":
            return None
        period = (directory / "cpu.cfs_period_us").read_text(encoding="ascii")
    if int(period) <= 0 or int(quota) <= 0:
        raise ValueError("Invalid CPU quota")
    return max(1, int(quota) // int(period))


def _memory_limit(directory, unified):
    filename = "memory.max" if unified else "memory.limit_in_bytes"
    value = (directory / filename).read_text(encoding="ascii").strip()
    if unified and value == "max":
        return None
    limit = int(value)
    if limit < 0:
        raise ValueError("Invalid memory limit")
    # The v1 unlimited sentinel is LONG_MAX rounded down to a page boundary.
    return None if not unified and limit >= 2**62 else limit


def _physical_memory():
    try:
        pages = os.sysconf("SC_PHYS_PAGES")
        size = os.sysconf("SC_PAGE_SIZE")
        if pages > 0 and size > 0:
            return pages * size
    except (AttributeError, OSError, ValueError) as error:
        logging.debug("Could not read physical memory: %s", error)
    return None


@lru_cache(maxsize=1)
def worker_count():
    # Interactive scripts and daemon processes cannot spawn an importable child.
    if current_process().daemon or getattr(sys.modules["__main__"], "__file__", None) == "<stdin>":
        return 1
    cpus = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count() or 1
    paths = _cgroup_dirs()
    cpu_limits = list(_limits(paths, "cpu", _cpu_limit))
    memory_limits = list(_limits(paths, "memory", _memory_limit))
    # An explicit unlimited value (None) is different from an unreadable controller.
    capacity = min([cpus, *(limit for limit in cpu_limits if limit is not None)])
    budgets = [size for size in [_physical_memory(), *memory_limits] if size is not None]
    if budgets:
        capacity = min(capacity, max(1, (min(budgets) // (1024 * 1024) - 384) // 192))
    if not cpu_limits or not memory_limits or not budgets:
        logging.warning("Incomplete CPU or memory limits, limiting query workers to at most %d", _FALLBACK_WORKERS)
        capacity = min(capacity, _FALLBACK_WORKERS)
    return capacity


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
