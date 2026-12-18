# Copyright (c) 2026 Huawei Technologies Co.,Ltd.
# MindStudio is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Independent local Metric and Trace files for each rank worker."""

from __future__ import annotations

import gzip
import os
import sys
import tempfile
from collections import deque
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path


def _run_roots(*directories: Path | None) -> tuple[Path, ...]:
    # Reserve one name across all windows without scanning historical Step directories.
    roots = []
    for directory in directories:
        if directory is None:
            continue
        directory.mkdir(mode=0o750, parents=True, exist_ok=True)
        runs = directory / ".runs"
        runs.mkdir(mode=0o750, exist_ok=True)
        if runs.is_symlink():
            raise OSError(f"unexpected symbolic link: {runs}")
        if not roots or not runs.samefile(roots[0]):
            roots.append(runs)
    return tuple(roots)


def _reserve_rank(roots: tuple[Path, ...], rank: int) -> str:
    """Exclusively claim the same run name under all enabled output roots."""
    run = 0
    while True:
        name = f"rank_{rank}" if not run else f"rank_{rank}_run_{run}"
        created = []
        try:
            for root in roots:
                path = root / name
                path.mkdir(mode=0o700)
                created.append(path)
            return name
        except OSError as error:
            for owned in created:
                owned.rmdir()
            if not isinstance(error, FileExistsError):
                raise
            # Two different mounts can expose the same backing directory with different
            # device IDs. If rollback removed the apparent conflict, stop probing names.
            if created and not os.path.lexists(path):
                raise OSError("output roots alias one another or changed during reservation") from error
            run += 1


class RankOutputs:
    """The supervisor prepares each rank after joining any previous worker for it."""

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
        self._roots = None
        self._keep = keep
        self._compress = compress
        self._metric_names = {}
        self._traces = {}

    def prepare(self, rank: int) -> bool:
        """Return whether this worker can export Trace after reserving its output paths."""
        self._metric_names.pop(rank, None)
        self._traces.pop(rank, None)
        try:
            if self._roots is None:
                self._roots = _run_roots(self._metric_dir, self._trace_dir)
            name = _reserve_rank(self._roots, rank)
        except OSError as error:
            if self._trace_dir is None or not self._metric_enabled:
                raise
            # Retry with Metric alone. A broken Metric path must still fail startup.
            if self._metric_dir is not None:
                name = _reserve_rank(_run_roots(self._metric_dir), rank)
            print(f"rank={rank} Trace disabled, metrics continue: {error}", file=sys.stderr, flush=True)
        else:
            if self._trace_dir is not None:
                self._traces[rank] = (name, deque())
        if self._metric_dir is not None:
            self._metric_names[rank] = name
        return rank in self._traces

    def metric_write(self, rank: int, first: int, last: int, payload: bytes):
        path = self._metric_dir / _window(first, last) / self._metric_names[rank] / "metric.jsonl"
        with _publish(path) as staging:
            if staging.write(payload) != len(payload):
                raise OSError(f"short metric write: {path}")

    def trace_write(self, rank: int, first: int, last: int, render):
        name, recent = self._traces[rank]
        directory = self._trace_dir / _window(first, last) / name
        # A previous run may have used the other compression setting.
        other = directory / ("trace.json" if self._compress else "trace.json.gz")
        if os.path.lexists(other):
            raise FileExistsError(other)
        path = directory / ("trace.json.gz" if self._compress else "trace.json")
        with _publish(path) as staging:
            if self._compress:
                with gzip.GzipFile(filename="", mode="wb", fileobj=staging, compresslevel=1, mtime=0) as stream:
                    render(stream.write)
            else:
                render(staging.write)

        if self._keep:
            recent.append(path)
            while len(recent) > self._keep:
                oldest = recent[0]
                oldest.unlink(missing_ok=True)
                _prune_directory(oldest.parent)
                recent.popleft()


def _window(first: int, last: int) -> str:
    return f"step_{first}" if first == last else f"step_{first}_{last}"


def _stage(path: Path):
    # Trace retention can prune either empty directory until the staging file exists.
    directory = path.parent
    step = directory.parent
    retries = 2
    while True:
        try:
            step.mkdir(mode=0o750, exist_ok=True)
            if step.is_symlink():
                raise OSError(f"unexpected symbolic link: {step}")
            directory.mkdir(mode=0o700, exist_ok=True)
            if directory.is_symlink():
                raise OSError(f"unexpected symbolic link: {directory}")
            return tempfile.NamedTemporaryFile(dir=directory, prefix=f".{path.name}-", delete=False)
        except FileNotFoundError:
            if not retries:
                raise
            retries -= 1


@contextmanager
def _publish(path: Path):
    """Publish a complete file atomically without replacing an existing result."""
    staging = _stage(path)
    try:
        with ExitStack() as cleanup:
            cleanup.callback(Path(staging.name).unlink, missing_ok=True)
            with staging:
                yield staging
            os.link(staging.name, path)
    except Exception:
        _prune_directory(path.parent)
        raise


def _prune_directory(directory: Path):
    # File errors propagate. Empty directory cleanup is best effort, since another
    # rank can be publishing in the Step or already removing it.
    with suppress(OSError):
        directory.rmdir()
        directory.parent.rmdir()
