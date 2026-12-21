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
import io
import logging
import os
import time
from collections import deque
from contextlib import suppress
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
        self._metrics[rank].publish(first, last, payload)

    def trace_write(self, rank: int, first: int, last: int, render):
        writer, recent = self._traces[rank]
        # Finish rendering (including the gzip trailer) before creating the final file.
        with io.BytesIO() as buffer:
            if self._compress:
                with gzip.GzipFile(filename="", mode="wb", fileobj=buffer, compresslevel=1, mtime=0) as stream:
                    render(stream.write)
            else:
                render(buffer.write)
            with buffer.getbuffer() as payload:
                path = writer.publish(first, last, payload)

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

    def publish(self, first, last, payload):
        directory = self._root / (f"step_{first}" if first == last else f"step_{first}_{last}")
        path, output = self._create(directory)
        try:
            with output as stream:
                if stream.write(payload) != len(payload):
                    raise OSError(f"short write: {path}")
        except Exception:
            with suppress(OSError):
                path.unlink()
            _prune_directory(directory)
            raise
        logging.info("Process output file written, steps: %s-%s, path: %s", first, last, path)
        return path

    def _create(self, directory):
        retries = 2
        self._last_ms = max(time.time_ns() // 1_000_000, self._last_ms + 1)
        while True:
            seconds, ms = divmod(self._last_ms, 1000)
            stamp = time.strftime("%Y%m%d%H%M%S", time.localtime(seconds))
            path = directory / f"{self._prefix}{stamp}{ms:03d}{self._suffix}"
            try:
                directory.mkdir(mode=0o750, exist_ok=True)
                if directory.is_symlink():
                    raise OSError(f"unexpected symbolic link: {directory}")
                return path, open(path, "xb", opener=lambda name, flags: os.open(name, flags, 0o600))
            except FileExistsError:
                # Retry a collision without overwriting another run's file.
                if not os.path.lexists(path):
                    raise
                self._last_ms += 1
            except FileNotFoundError:
                # Retention can prune an empty step between mkdir and open.
                if not retries:
                    raise
                retries -= 1


def _prune_directory(directory: Path):
    # A shared step may still contain files from other ranks, runs or output types.
    with suppress(OSError):
        directory.rmdir()
