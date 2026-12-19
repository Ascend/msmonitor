# Copyright (c) 2026 Huawei Technologies Co.,Ltd.
# MindStudio is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Publish one complete local file per rank and Step window."""

from __future__ import annotations

import gzip
import logging
import os
import tempfile
import time
from collections import deque
from contextlib import ExitStack, suppress
from pathlib import Path


class RankOutputs:
    """Create fresh writers after the previous worker for a rank has drained."""

    def __init__(
        self,
        metric_dir: Path | None,
        trace_dir: Path | None,
        keep: int,
        compress: bool,
        *,
        remote_metric: bool = False,
    ):
        self._metric_dir = metric_dir
        self._trace_dir = trace_dir
        self._metric_enabled = metric_dir is not None or remote_metric
        self._keep = keep
        self._compress = compress
        self._metrics = {}
        self._traces = {}

    def prepare(self, rank: int, pid: int) -> bool:
        """Use the source JSONL PID, not the PID of the processor writing this file."""
        if self._metric_dir is not None:
            self._metrics[rank] = _Writer(self._metric_dir, "metric", pid, rank, ".jsonl")
        if self._trace_dir is None:
            return False
        self._traces.pop(rank, None)
        try:
            suffix = ".json.gz" if self._compress else ".json"
            self._traces[rank] = (_Writer(self._trace_dir, "trace", pid, rank, suffix), deque())
        except OSError as error:
            if not self._metric_enabled:
                raise
            logging.error("rank=%s Trace disabled, metrics continue: %s", rank, error)
            return False
        return True

    def metric_write(self, rank: int, first: int, last: int, payload: bytes):
        def write(staging):
            if staging.write(payload) != len(payload):
                raise OSError(f"short metric write: {staging.name}")

        self._metrics[rank].publish(first, last, write)

    def trace_write(self, rank: int, first: int, last: int, render):
        def write(staging):
            if self._compress:
                with gzip.GzipFile(filename="", mode="wb", fileobj=staging, compresslevel=1, mtime=0) as stream:
                    render(stream.write)
            else:
                render(staging.write)

        writer, recent = self._traces[rank]
        path = writer.publish(first, last, write)
        if self._keep:
            recent.append(path)
            while len(recent) > self._keep:
                oldest = recent[0]
                oldest.unlink(missing_ok=True)
                _prune_directory(oldest.parent)
                recent.popleft()


class _Writer:
    """One writer per rank and output type. Only its owning worker updates the clock."""

    def __init__(self, root, kind, pid, rank, suffix):
        root.mkdir(mode=0o750, parents=True, exist_ok=True)
        self._root = root
        self._prefix = f"msmonitor_{kind}_{pid}_"
        self._suffix = f"_{rank}{suffix}"
        self._last_ms = 0

    def publish(self, first, last, write):
        directory = self._root / (f"step_{first}" if first == last else f"step_{first}_{last}")
        staging = _stage(directory)
        try:
            with ExitStack() as cleanup:
                cleanup.callback(Path(staging.name).unlink, missing_ok=True)
                with staging:
                    write(staging)
                path = self._link(staging.name, directory)
        except Exception:
            _prune_directory(directory)
            raise
        logging.info("Process output file written, steps: %s-%s, path: %s", first, last, path)
        return path

    def _link(self, staging, directory):
        # Retry name collisions without re-rendering or overwriting another run's file.
        self._last_ms = max(time.time_ns() // 1_000_000, self._last_ms + 1)
        while True:
            seconds, ms = divmod(self._last_ms, 1000)
            stamp = time.strftime("%Y%m%d%H%M%S", time.localtime(seconds))
            path = directory / f"{self._prefix}{stamp}{ms:03d}{self._suffix}"
            try:
                os.link(staging, path)
                return path
            except FileExistsError:
                if not os.path.lexists(path):
                    raise
                self._last_ms += 1


def _stage(directory: Path):
    # Retention can remove an empty step between mkdir and creation of the staging file.
    retries = 2
    while True:
        try:
            directory.mkdir(mode=0o750, exist_ok=True)
            if directory.is_symlink():
                raise OSError(f"unexpected symbolic link: {directory}")
            return tempfile.NamedTemporaryFile(dir=directory, prefix=".msmonitor-", delete=False)
        except FileNotFoundError:
            if not retries:
                raise
            retries -= 1


def _prune_directory(directory: Path):
    # A shared step may still contain files from other ranks, runs or output types.
    with suppress(OSError):
        directory.rmdir()
