# Copyright (c) 2026 Huawei Technologies Co.,Ltd.
# MindStudio is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Command implementations for the msmonitor CLI.

Four entry points, divided by responsibility between the dynolog daemon and npumonitor:

* ``start``           start the collector (collection control process) and data processing child
                      process, without delivering a collection config
* ``stop``            deliver the stop config and then shut down the collector
* ``collect start``   deliver the collection config; start the collector automatically if absent
* ``collect stop``    deliver the stop config while keeping the collector resident

Communication between the collector and the training-side PTA monitor process is handled by
``msmonitor_cli.collector``.

Every command's result is printed by ``render.print_result`` as a large LOGO plus a field
table. ``start --follow`` keeps the terminal attached after startup and streams the logs of
both child processes; Ctrl+C and ``msmonitor stop`` both stop the two processes.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import signal
import socket
import struct
import subprocess  # nosec B404
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, TextIO, Tuple

from . import render
from .config import (
    CONFIG_FILE,
    DEFAULT_STATE_DIR,
    PROCESSOR_PID_FILE,
    READY_FILE,
    SOCKET_FILE,
    OUTPUT_FLUSH_FILE,
    ConfigError,
    MonitorConfig,
    _host_name,
    remove_state_files,
    resolve,
    state_file,
    validate,
    validate_collect,
    validate_collector,
    apply_shared_enrollment,
    validate_output,
)

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_CONFIG = 2
EXIT_BACKEND = 3

COLLECTOR_MODULE = "msmonitor_cli.collector"
PROCESSOR_MODULE = "msmonitor_cli.processor"

# Match C++ Metadata{size_t size; char type[32];}
METADATA_FMT = "=Q32s"
METADATA_SIZE = struct.calcsize(METADATA_FMT)
MAX_IPC_MESSAGE_SIZE = 4096
CTRL_TIMEOUT_S = 5.0
COLLECT_STOP_TIMEOUT_S = 300
STOP_POLL_INTERVAL_S = 0.2
# Poll interval between log reads and liveness checks in --follow mode
FOLLOW_POLL_INTERVAL_S = 0.2

# The same startup parameters are used for the state file and child process command line.
PROCESSOR_FIELDS = {
    "output_dir": {"required": True, "help": "root directory for job outputs"},
    "job_id": {"required": True},
    "trace_dir": {},
    "trace_steps_per_file": {"type": int, "help": "steps contained in each trace file"},
    "trace_keep_files": {"type": int, "help": "trace files to keep; older files are removed"},
    "metric_dir": {},
    "metric_step_per_file": {"type": int},
    "compress": {"choices": ("on", "off")},
    "remote_write_url": {},
    "token_file": {},
    "ca_file": {},
    "monitor_target": {"help": "comma-separated output targets: trace, metric"},
}


def _cli_values(args) -> Dict[str, Any]:
    # stop takes no arguments; other parameters fall back to defaults
    return {
        **{key: getattr(args, key, None) for key in PROCESSOR_FIELDS},
        "activity_kind": getattr(args, "mspti_activity_kind", None),
        "json_rotate_log_lines": getattr(args, "json_rotate_log_lines", None),
        "json_rotate_log_files": getattr(args, "json_rotate_log_files", None),
    }


def load_config(args) -> MonitorConfig:
    cfg = resolve(_cli_values(args))
    # Single-instance constraint: the state directory is fixed, so stop can locate it without arguments
    cfg.state_dir = os.path.expanduser(DEFAULT_STATE_DIR)
    # Training processes resolve this path from their own cwd, so it must be absolute
    cfg.output_dir = os.path.abspath(os.path.expanduser(cfg.output_dir)) if cfg.output_dir else ""
    return cfg


def _ready_path(cfg: MonitorConfig) -> Path:
    return state_file(cfg.state_dir, READY_FILE)


def _socket_path(cfg: MonitorConfig) -> Optional[Path]:
    try:
        return Path(state_file(cfg.state_dir, SOCKET_FILE).read_text(encoding="utf-8").strip())
    except OSError:
        return None


def _read_pid(path: Path) -> Optional[int]:
    try:
        return int(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def _proc_state(pid: int) -> Optional[str]:
    """Process state character from ``/proc/<pid>/stat``; return None when procfs is unavailable or unreadable."""
    try:
        stat = Path("/proc/{}/stat".format(pid)).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    try:
        # The second field is comm, which may contain spaces and parentheses; the state follows the last ')'
        return stat.rsplit(")", 1)[1].split()[0]
    except IndexError:
        return None


def _pid_alive(pid: int) -> bool:
    """Whether the process is still running; an exited but unreaped zombie counts as exited.

    ``os.kill(pid, 0)`` also succeeds for zombie processes. In ``--follow`` mode msmonitor
    itself is the parent of both child processes, so not distinguishing zombies would make
    the stop logic keep waiting for already exited children.
    """
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return _proc_state(pid) != "Z"


def _reap(pid: Optional[int]) -> None:
    """Non-blocking reap of exited child processes; silently ignore processes that are not our children."""
    waitpid = getattr(os, "waitpid", None)
    wnohang = getattr(os, "WNOHANG", None)
    if pid is None or waitpid is None or wnohang is None:
        return
    try:
        waitpid(pid, wnohang)
    except OSError:
        pass


def _is_module_alive(pid: int, module: str) -> bool:
    """Alive and actually the target child process: verify cmdline to avoid misjudging a reused pid."""
    if not _pid_alive(pid):
        return False
    try:
        cmdline = Path("/proc/{}/cmdline".format(pid)).read_bytes()
    except OSError:
        # Environments without /proc degrade to the liveness check
        return True
    return module.encode() in cmdline


def _running_pid(cfg: MonitorConfig) -> Optional[int]:
    """Return the pid of a live collector; `.ready` is removed when the collector exits,
    so stale records are not trusted.
    """
    pid = _read_pid(_ready_path(cfg))
    if pid and _is_module_alive(pid, COLLECTOR_MODULE):
        return pid
    return None


def _processor_options(cfg: MonitorConfig) -> dict[str, Any]:
    options = {key: getattr(cfg, key) for key in PROCESSOR_FIELDS}
    if "metric" not in cfg.local_targets:
        options.pop("metric_step_per_file")
    options["monitor_target"] = ",".join(cfg.monitor_target)
    return options


def _write_started_config(cfg: MonitorConfig) -> None:
    """Persist the process-level parameters of ``start`` for reuse by ``collect start``."""
    doc = _processor_options(cfg)
    state_file(cfg.state_dir, CONFIG_FILE).write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")


def _read_started_config(cfg: MonitorConfig) -> Optional[Dict[str, Any]]:
    try:
        doc = json.loads(state_file(cfg.state_dir, CONFIG_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


def _remove_started_config(cfg: MonitorConfig) -> None:
    remove_state_files(cfg.state_dir, (CONFIG_FILE,))


def _started_output_dir(cfg: MonitorConfig) -> str:
    """Persisted output_dir for commands that omit it; return ``-`` when absent."""
    saved = _read_started_config(cfg) or {}
    return saved.get("output_dir") or "-"


def _purge_runtime_files(cfg: MonitorConfig) -> None:
    remove_state_files(cfg.state_dir, (READY_FILE, SOCKET_FILE))


def _send_ctrl(path: Path, doc: Dict[str, Any], timeout: float = CTRL_TIMEOUT_S) -> Tuple[bool, str]:
    """Send a control message directly to the collector's UNIX socket and wait for an ack.

    The frame format matches the PTA side: 40-byte Metadata + payload, with type fixed to ``ctrl``.
    Returns ``(success, ack text)``: on success ack is the collector's reply text
    (``"ok"``, ``"ok waiting"``, ``"ok armed=N"`` or ``"ok pending=N"``); on failure it is the failure
    reason, used to distinguish missing socket, connection refused, timeout, and other repair directions.
    """
    payload = json.dumps(doc, ensure_ascii=False).encode("utf-8")
    if len(payload) > MAX_IPC_MESSAGE_SIZE:
        raise ConfigError("control message exceeds {} bytes".format(MAX_IPC_MESSAGE_SIZE))
    frame = struct.pack(METADATA_FMT, len(payload), b"ctrl") + payload

    client = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)  # pylint: disable=no-member
    try:
        # The collector replies through C++ SetSocketAdress, whose addrlen for abstract
        # addresses is 4 + strlen(name), one '\0' more than the POSIX convention. Python
        # bind registers names with 3 + strlen(name) by default; the 1-byte difference makes
        # exact name matching in the kernel fail and the ack never arrives. Add an explicit
        # '\0' here to match the C++ addrlen.
        client.bind(b"\0msmonitorctl" + str(os.getpid()).encode() + b"\0")
        client.settimeout(timeout)
        client.sendto(frame, str(path))
        data = client.recv(METADATA_SIZE + MAX_IPC_MESSAGE_SIZE)
    except OSError as e:
        return False, "{}: {}".format(type(e).__name__, e)
    finally:
        client.close()

    if len(data) < METADATA_SIZE:
        return False, "ack shorter than {} bytes".format(METADATA_SIZE)
    size, _ = struct.unpack(METADATA_FMT, data[:METADATA_SIZE])
    text = data[METADATA_SIZE : METADATA_SIZE + size].decode("utf-8", "replace")
    if text.startswith("err:"):
        return False, text[4:]
    if text not in ("ok", "ok waiting") and not text.startswith(("ok armed=", "ok pending=")):
        return False, "collector replied without ok"
    return True, text


def build_reply(cfg: MonitorConfig) -> str:
    """Build the KEY=VALUE text returned to the PTA monitor process (MSPTI Monitor collection).

    The PTA-side ConfigContext uses ``is_valid`` to determine config validity and
    ``NPU_MONITOR_START`` to select the monitor branch; the C++ InputParser requires booleans
    to be true/false literals, REPORT_INTERVAL_S to be uint32, and EXPORT_TYPE to be Jsonl
    (this CLI only writes Jsonl).
    """
    return "\n".join(
        [
            "is_valid=true",
            "MSPTI_ACTIVITY_KIND={}".format(",".join(cfg.activity_kind or ())),
            "REPORT_INTERVAL_S={}".format(int(cfg.report_interval_s)),
            "DURATION={}".format(cfg.duration_s or 0),
            "NPU_MONITOR_START=true",
            "NPU_MONITOR_STOP=false",
            f"NPU_MONITOR_LOG_FILE={cfg.jsonl_dir}",
            "NPU_MONITOR_EXPORT_TYPE=Jsonl",
            f"JSONL_ROTATE_LOG_LINES={cfg.json_rotate_log_lines}",
            f"JSONL_ROTATE_LOG_FILES={cfg.json_rotate_log_files}",
        ]
    )


def build_stop_reply(cfg: MonitorConfig) -> str:
    """Build the KEY=VALUE text for stopping collection.

    The field set matches start: the C++ InputParser requires all 7 mandatory keys; if any is
    missing, the entire config is discarded and stop silently has no effect.
    """
    return (
        build_reply(cfg)
        .replace("NPU_MONITOR_START=true", "NPU_MONITOR_START=false")
        .replace("NPU_MONITOR_STOP=false", "NPU_MONITOR_STOP=true")
    )


def _validate(cfg: MonitorConfig) -> None:
    """Full validation for tests and scenarios that need to validate both sides at once."""
    validate(cfg)


def _validate_start_options(args, cfg: MonitorConfig) -> None:
    """Reject trace-only options that would otherwise be silently ignored."""
    if "trace" in cfg.monitor_target:
        return
    for attr, option in (
        ("compress", "--compress"),
        ("trace_steps_per_file", "--trace-steps-per-file"),
        ("trace_keep_files", "--trace-keep-files"),
    ):
        if getattr(args, attr, None) is not None:
            raise ConfigError("{} requires --monitor-target to include trace".format(option))


def _user_name() -> str:
    getuid = getattr(os, "getuid", None)
    if getuid is None:
        return os.environ.get("USERNAME") or "unknown"
    try:
        import pwd

        return pwd.getpwuid(getuid()).pw_name  # pylint: disable=not-callable
    except (ImportError, KeyError):
        return str(getuid())  # pylint: disable=not-callable


def _log_dir(cfg: MonitorConfig) -> Path:
    """Log directory: defaults to the log subdirectory of the collection output directory,
    overridable by ``MSMONITOR_LOG_PATH``.
    """
    override = os.environ.get("MSMONITOR_LOG_PATH", "").strip()
    return Path(os.path.expanduser(override)) if override else cfg.job_dir / "log"


def _log_path(cfg: MonitorConfig, name: str) -> Path:
    """Log file for a child process started this time: ``msmonitor_<name>.<host>.<user>.log.<time>``.

    Naming follows the training-side glog, one file per start, so multiple users and runs
    do not mix in the same file.
    """
    stamp = time.strftime("%Y%m%d-%H%M%S")
    return _log_dir(cfg) / "msmonitor_{}.{}.{}.log.{}".format(name, _host_name(), _user_name(), stamp)


PRUNE_LOG_FILES = 5


def _prune_logs(log_path: Path) -> None:
    """Keep the current log and its newest siblings for this child, host and user."""
    pattern = re.compile(re.escape(log_path.stem) + r"\.[0-9]{8}-[0-9]{6}")
    try:
        with os.scandir(log_path.parent) as entries:
            files = [
                entry.name
                for entry in entries
                if pattern.fullmatch(entry.name)
                and entry.name != log_path.name
                and entry.is_file(follow_symlinks=False)
            ]
    except OSError:
        return
    files.sort(reverse=True)
    for name in files[PRUNE_LOG_FILES - 1 :]:
        try:
            (log_path.parent / name).unlink()
        except OSError:
            pass


def _collector_log_path(cfg: MonitorConfig) -> Path:
    return _log_path(cfg, "collector")


def _spawn_detached(argv: List[str], log_path: Path) -> subprocess.Popen:
    """Start a detached child with stdout, stderr and native logs in the same directory."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ, MSMONITOR_LOG_PATH=str(log_path.parent))
    with open(log_path, "ab") as log:
        _prune_logs(log_path)
        return subprocess.Popen(  # nosec B603
            argv,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            start_new_session=True,
            close_fds=True,
            env=env,
        )


def _ensure_dir(path: str, *, writable: bool = False) -> None:
    """Create a directory using the repository's safety checks (reject symlink directories)."""
    # Lazy import: the IPCMonitor package loads the extension .so only when its public API is
    # accessed, so pure argument parsing does not depend on it
    from IPCMonitor.file_manager import FileManager

    try:
        FileManager.make_dir_safety(path)
    except RuntimeError as exc:
        raise ConfigError(str(exc))
    if writable and (not os.path.isdir(path) or not os.access(path, os.W_OK | os.X_OK)):
        raise ConfigError(f"export directory is not writable: {path}")


def _ensure_input_dir(cfg: MonitorConfig) -> None:
    _ensure_dir(cfg.output_dir)
    _ensure_dir(str(cfg.job_dir))
    _ensure_dir(str(cfg.jsonl_dir))


def _ensure_collector(cfg: MonitorConfig) -> Tuple[int, Optional[Path]]:
    """Ensure the collector is alive and return ``(pid, log path used by this start)``.

    If the collector is already running there is no new log, and the returned path is None. The
    log path must be returned by the starter: hostname precedes the timestamp in log file names,
    so sorting by name in a shared directory could select someone else's log.
    """
    pid = _running_pid(cfg)
    if pid:
        return pid, None

    _purge_runtime_files(cfg)
    log_path = _collector_log_path(cfg)
    proc = _spawn_detached([sys.executable, "-m", COLLECTOR_MODULE], log_path)

    deadline = time.time() + 10.0
    while time.time() < deadline:
        pid = _running_pid(cfg)
        if pid:
            return pid, log_path
        if proc.poll() is not None:
            break
        time.sleep(0.05)

    _purge_runtime_files(cfg)
    raise ConfigError("failed to start collector, see log: {}".format(log_path))


def _processor_log_path(cfg: MonitorConfig) -> Path:
    return _log_path(cfg, "processor")


def _processor_pid_path(cfg: MonitorConfig) -> Path:
    return state_file(cfg.state_dir, PROCESSOR_PID_FILE)


def _running_processor_pid(cfg: MonitorConfig) -> Optional[int]:
    pid = _read_pid(_processor_pid_path(cfg))
    if pid and _is_module_alive(pid, PROCESSOR_MODULE):
        return pid
    return None


def _processor_argv(cfg: MonitorConfig) -> List[str]:
    argv = [sys.executable, "-m", PROCESSOR_MODULE]
    for key, value in _processor_options(cfg).items():
        if value != "":
            argv += ["--" + key.replace("_", "-"), str(value)]
    return argv


def _ensure_processor(cfg: MonitorConfig, warnings: Optional[List[str]] = None) -> Tuple[Optional[int], Optional[Path]]:
    """Start the data processing child process; startup failure only warns and does not affect collection.

    Returns ``(pid, log path used by this start)``: pid is None when the processor is already
    running or startup fails, and there is no new log. Warnings go directly to stderr by default;
    when ``warnings`` is given they are appended so the caller can print them after the result
    table, keeping the LOGO first.
    """
    pid = _running_processor_pid(cfg)
    if pid:
        return pid, None

    log_path = _processor_log_path(cfg)
    # Keep bearer credentials out of argv and state files.
    proc = _spawn_detached(_processor_argv(cfg), log_path)
    _processor_pid_path(cfg).write_text(str(proc.pid), encoding="utf-8")

    deadline = time.time() + 0.5
    while time.time() < deadline:
        if proc.poll() is not None:
            try:
                _processor_pid_path(cfg).unlink()
            except OSError:
                pass
            message = "warning: data processing process exited after start (code={}), see log: {}".format(
                proc.returncode, log_path
            )
            if warnings is None:
                print(message, file=sys.stderr)
            else:
                warnings.append(message)
            return None, log_path
        time.sleep(0.05)
    return proc.pid, log_path


STOP_DRAIN_WARN_S = 30.0


def _terminate(pid: int) -> None:
    """After SIGTERM, wait for the process to finish processing persisted data and exit on its own; do not force kill.

    Data integrity takes precedence over exit speed: draining may be slow (NFS writes, network
    stalls) and the wait is unbounded, but print a waiting notice and warn once after a timeout
    so users are not left staring at a silent hang.
    """
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return
    print("waiting for pid {} to drain and exit ...".format(pid), flush=True)
    waited = 0.0
    warned = False
    while _pid_alive(pid):
        time.sleep(0.05)
        waited += 0.05
        if waited >= STOP_DRAIN_WARN_S and not warned:
            print(
                "pid {} still exiting after {:.0f}s, keep waiting; "
                "kill it manually only if it is definitely stuck".format(pid, waited),
                flush=True,
            )
            warned = True


def _stop_processor(cfg: MonitorConfig) -> Optional[int]:
    """Wait for the data processing child process to finish and exit; return the reaped pid."""
    pid = _running_processor_pid(cfg)
    if pid:
        _terminate(pid)
    try:
        _processor_pid_path(cfg).unlink()
    except OSError:
        pass
    return pid


class _LogTail:
    """Incrementally read a child process log file.

    Wait until the file exists, then read from the beginning; return only complete lines and
    keep a partial line in the buffer. With ``final=True`` flush the remaining content too,
    so the last line is not lost after the process exits. If the log is truncated or renamed
    and recreated, reopen the new file and read from the start.
    """

    def __init__(self, name: str, path: Path) -> None:
        self.name = name
        self.path = path
        self._handle = None
        self._pending = b""

    def _replaced(self) -> bool:
        """The file at the path is no longer the one the handle points to (recreated after rename/rotate)."""
        try:
            current = os.stat(self.path)
            opened = os.fstat(self._handle.fileno())
        except OSError:
            # Path missing: the file was deleted but the handle is still readable; finish reading the old content
            return False
        return (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino)

    def read_lines(self, final: bool = False) -> List[str]:
        try:
            if self._handle is not None and self._replaced():
                self._handle.close()
                self._handle = None
                self._pending = b""
            if self._handle is None:
                # Keep open while following: the child process keeps appending, so do not use with
                self._handle = open(self.path, "rb")  # noqa: SIM115  # pylint: disable=consider-using-with
            handle = self._handle
            if handle.tell() > os.fstat(handle.fileno()).st_size:
                # Log was truncated; read from the start again
                handle.seek(0)
                self._pending = b""
            self._pending += handle.read()
        except OSError:
            return []
        *lines, self._pending = self._pending.split(b"\n")
        if final and self._pending:
            lines.append(self._pending)
            self._pending = b""
        return [line.decode("utf-8", "replace").rstrip("\r") for line in lines]

    def close(self) -> None:
        if self._handle is not None:
            try:
                self._handle.close()
            except OSError:
                pass
            self._handle = None


def _stream_logs(
    tails: Sequence[_LogTail],
    alive: Callable[[], bool],
    out: TextIO,
    color: bool = False,
    poll_interval_s: float = FOLLOW_POLL_INTERVAL_S,
) -> None:
    """Write new log lines from each source to the terminal; after all processes exit,
    read remaining content, then return.
    """
    while True:
        for tail in tails:
            for line in tail.read_lines():
                out.write(render.format_log_line(tail.name, line, color))
        out.flush()
        if not alive():
            for tail in tails:
                for line in tail.read_lines(final=True):
                    out.write(render.format_log_line(tail.name, line, color))
            out.flush()
            return
        time.sleep(poll_interval_s)


def _install_interrupt_handler() -> Optional[object]:
    """Make SIGTERM and Ctrl+C take the same stop path; return the original handler for restoration."""

    def _raise_interrupt(_signum, _frame):  # noqa: ARG001 - signal signature is fixed
        raise KeyboardInterrupt

    try:
        return signal.signal(signal.SIGTERM, _raise_interrupt)
    except ValueError:
        # Signal handlers cannot be registered from a non-main thread
        return None


def _restore_interrupt_handler(previous: Optional[object]) -> None:
    if previous is None:
        return
    try:
        signal.signal(signal.SIGTERM, previous)
    except (TypeError, ValueError):
        pass


def _silence_stdout() -> None:
    """Point stdout to /dev/null after the downstream pipe closes, to avoid another error when the interpreter exits."""
    try:
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
    except (AttributeError, OSError, ValueError):
        pass


def _stop_all(cfg: MonitorConfig) -> Tuple[Optional[int], Optional[int], bool]:
    """Stop the collector, wait for the processor to finish and exit, and clean up runtime state.

    Returns ``(processor pid, collector pid, whether the stop config was delivered)``; the pid is
    None when the corresponding process is not running.
    """
    pid = _running_pid(cfg)
    delivered = True
    if pid:
        sock_path = _socket_path(cfg)
        delivered = sock_path is not None and _send_ctrl(sock_path, {"enabled": False})[0]
        _terminate(pid)
    processor_pid = _stop_processor(cfg)
    _purge_runtime_files(cfg)
    _remove_started_config(cfg)
    return processor_pid, pid, delivered


def _stopped_rows(processor_pid: Optional[int], pid: Optional[int]) -> List[Tuple[str, str]]:
    return [
        ("Processor Pid", "stopped ({})".format(processor_pid) if processor_pid else "not running"),
        ("Collector Pid", "stopped ({})".format(pid) if pid else "not running"),
    ]


def _follow(cfg: MonitorConfig, collector_log: Path, processor_log: Optional[Path]) -> int:
    """Follow collector and processor logs in the foreground; Ctrl+C is equivalent to ``msmonitor stop``.

    Log paths are passed in by the starter rather than selected by name: sorting by name in a
    shared directory could follow someone else's log.
    """
    tails = [_LogTail("collector", collector_log)]
    if processor_log is not None and processor_log.is_file():
        tails.append(_LogTail("processor", processor_log))

    out = sys.stdout
    color = render.supports_color(out)
    out.write(render.follow_header(color=color, unicode=render.supports_unicode(out)))
    out.flush()

    previous = _install_interrupt_handler()
    # This process is the parent of both child processes: reap exited children while following to avoid zombies
    child_pids = [pid for pid in (_running_pid(cfg), _running_processor_pid(cfg)) if pid]

    def _alive() -> bool:
        for child_pid in child_pids:
            _reap(child_pid)
        return _running_pid(cfg) is not None or _running_processor_pid(cfg) is not None

    try:
        _stream_logs(tails, _alive, out, color)
    except KeyboardInterrupt:
        # Ctrl+C only cleans up: stop both child processes and exit directly without printing a table
        out.write("\nstopping msmonitor ...\n")
        out.flush()
        try:
            _, pid, delivered = _stop_all(cfg)
        except KeyboardInterrupt:
            _purge_runtime_files(cfg)
            _remove_started_config(cfg)
            print("warning: stop interrupted; run 'msmonitor stop' to finish", file=sys.stderr)
            return EXIT_ERROR
        for child_pid in child_pids:
            _reap(child_pid)
        if pid and not delivered:
            print("warning: stop config not delivered; training processes may keep collecting", file=sys.stderr)
    except BrokenPipeError:
        # Downstream (e.g. `| head`) closed the pipe: stop following only; the processes keep running in the background
        _silence_stdout()
        return EXIT_OK
    else:
        out.write("\nmsmonitor is no longer running; follow ended\n")
        out.flush()
    finally:
        for tail in tails:
            tail.close()
        _restore_interrupt_handler(previous)
    return EXIT_OK


def _start_rows(cfg: MonitorConfig, pid: int, processor_pid: Optional[int]) -> List[Tuple[str, str]]:
    """Start result table: process-level parameters, both child pids and the log directory.

    Only the directory is shown, not the file: the file name includes host, user and timestamp,
    which is too long and wraps, and is not convenient to copy.
    """
    rows = [
        ("Job Id", cfg.job_id or "-"),
        ("Output Dir", cfg.output_dir),
        ("Log", str(_log_dir(cfg))),
        ("Monitor Target", ", ".join(cfg.monitor_target)),
    ]
    if "trace" in cfg.monitor_target:
        rows += [
            ("Trace Dir", str(cfg.export_dir("trace"))),
            ("Trace Compress", cfg.compress),
            ("Trace Steps/File", str(cfg.trace_steps_per_file)),
            ("Trace Keep Files", str(cfg.trace_keep_files)),
        ]
    if "metric" in cfg.local_targets:
        rows += [
            ("Metric Dir", str(cfg.export_dir("metric"))),
            ("Metric Steps/File", str(cfg.metric_step_per_file)),
        ]
    elif "metric" in cfg.monitor_target:
        rows += [
            ("Center Url", cfg.remote_write_url or "-"),
            ("Token File", cfg.token_file or "-"),
            ("Ca File", cfg.ca_file or "-"),
        ]
    return rows + [
        ("Collector Pid", str(pid)),
        ("Processor Pid", str(processor_pid) if processor_pid else "not running"),
    ]


def cmd_start(args) -> int:
    """Start the collector (collection control process) and data processing child process,
    without delivering a collection config.

    Corresponds to ``dynolog daemon``: once started it replies with an empty config to training-side
    ``req`` messages, which the PTA side parses as an empty dict and skips, so collection does not
    begin; collection starts only after ``msmonitor collect start`` delivers a config. The first
    collector start persists parameters to ``.config.json`` and passes them unchanged to the data
    processing child process. With ``--follow`` it switches to foreground log following after startup.
    """
    follow = bool(getattr(args, "follow", False))
    cfg = load_config(args)
    validate_output(cfg)
    _validate_start_options(args, cfg)

    if _running_pid(cfg):
        # start only starts processes once: when an instance already exists, print one line and do
        # not start or fill in any process; repeated start creates no new log and --follow does not attach
        print("msmonitor is already running")
        return EXIT_OK

    apply_shared_enrollment(cfg)
    validate_collector(cfg)
    _ensure_dir(cfg.state_dir)
    _ensure_input_dir(cfg)
    _ensure_dir(str(_log_dir(cfg)))
    directories = [cfg.trace_dir, cfg.metric_dir, *(str(cfg.export_dir(target)) for target in cfg.local_targets)]
    for directory in dict.fromkeys(directories):
        if directory:
            _ensure_dir(directory, writable=True)

    warnings: List[str] = []
    pid, collector_log = _ensure_collector(cfg)
    _write_started_config(cfg)
    processor_pid, processor_log = _ensure_processor(cfg, warnings)

    rows = _start_rows(cfg, pid, processor_pid)
    render.print_result(rows)
    for warning in warnings:
        print(warning, file=sys.stderr)
    if follow:
        return _follow(cfg, collector_log, processor_log)
    return EXIT_OK


def cmd_collect_start(args) -> int:
    """Deliver the collection config; output_dir / job_id reuse the values from ``msmonitor start``."""
    cfg = load_config(args)
    if _running_pid(cfg) is None and _running_processor_pid(cfg) is None:
        # Consistent with stop / collect stop: print one line when the service is not running
        print("msmonitor is not running")
        return EXIT_OK
    saved = _read_started_config(cfg)
    if not saved or not saved.get("output_dir") or not saved.get("job_id"):
        raise ConfigError(
            "'msmonitor start' has not been run, or it did not set "
            "--output-dir and --job-id; run 'msmonitor start --output-dir <dir> --job-id <id>' first"
        )
    cfg.output_dir = saved["output_dir"]
    cfg.job_id = saved["job_id"]
    marker_added = "Marker" not in cfg.activity_kind
    validate_collect(cfg)

    payload = {
        "enabled": True,
        "marker_added": marker_added,
        "reply": build_reply(cfg),
        "stop_reply": build_stop_reply(cfg),
    }

    _ensure_input_dir(cfg)
    pid, _ = _ensure_collector(cfg)

    sock_path = _socket_path(cfg)
    if sock_path is None:
        raise ConfigError("collector socket file not found (pid={})".format(pid))
    ok, ack = _send_ctrl(sock_path, payload)
    if not ok:
        raise ConfigError(
            "failed to send collection config to collector (pid={}, socket={}): {}".format(pid, sock_path, ack)
        )
    if ack == "ok armed=0":
        # A collector started before upgrade cannot deliver a pre-start configuration.
        print("Collector does not support early start. Restart msmonitor or retry after registration.", file=sys.stderr)
        return EXIT_ERROR

    note = (
        "Waiting for training registration"
        if ack == "ok waiting"
        else "Training clients apply the config on their next poll"
    )
    rows = [
        ("Collector Pid", str(pid)),
        ("Job Id", cfg.job_id or "-"),
        ("Output Dir", cfg.output_dir),
        ("Activity Kind", ",".join(cfg.activity_kind or ())),
        ("Jsonl Rotate Lines", str(cfg.json_rotate_log_lines)),
        ("Jsonl Rotate Files", str(cfg.json_rotate_log_files)),
        ("Note", note),
    ]
    render.print_result(rows)
    return EXIT_OK


def _wait_for_stop(cfg, sock_path, timeout):
    deadline = time.monotonic() + timeout
    stop_id = secrets.token_hex(16)
    processor_pid = _running_processor_pid(cfg)

    def remaining(stage):
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise ConfigError(f"collect stop timed out waiting for {stage}. Check collector and processor logs")
        return seconds

    def poll(doc, stage="the collector"):
        ok, reply = _send_ctrl(sock_path, doc, min(CTRL_TIMEOUT_S, remaining(stage)))
        if not ok:
            raise ConfigError(f"could not confirm collection stop while waiting for {stage}: {reply}")
        prefix, separator, status = reply.partition("=")
        count, _, detail = status.partition(" ")
        if prefix != "ok pending" or not separator or not count.isdecimal():
            raise ConfigError("collector cannot confirm stop. Restart msmonitor after upgrading")
        return int(count), detail

    def wait(stage):
        time.sleep(min(STOP_POLL_INTERVAL_S, remaining(stage)))

    pending, detail = poll({"enabled": False, "stop_id": stop_id})
    while pending:
        stage = f"training clients to stop (pending={pending}, {detail})"
        wait(stage)
        pending, detail = poll({"stop_status": stop_id}, stage)

    if not processor_pid:
        raise ConfigError("cannot confirm output because the processor is not running")
    # Only request the final scan after the producers have stopped. A private directory
    # keeps an earlier or timed-out command's acknowledgement from satisfying this one.
    try:
        state_dir = os.path.expanduser(cfg.state_dir)
        with tempfile.TemporaryDirectory(prefix=f"{OUTPUT_FLUSH_FILE}.{processor_pid}.", dir=state_dir) as folder:
            done = Path(folder) / "done"
            while not done.exists():
                if _running_processor_pid(cfg) != processor_pid:
                    raise ConfigError("processor exited or restarted before output was confirmed")
                wait("the processor to finish parsing and writing output")
            result = done.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"could not confirm output: {exc}") from exc
    pending, detail = poll({"stop_status": stop_id, "complete": True}, "final stop confirmation")
    if pending:
        raise ConfigError(f"training clients changed during export ({detail}). Retry collect stop")
    if result != "ok":
        raise ConfigError("collection ended with errors: " + result)


def cmd_collect_stop(args) -> int:
    """Wait for the node's training processes to stop collecting and for the processor to finish
    and write the final batch.
    """
    timeout = getattr(args, "timeout", COLLECT_STOP_TIMEOUT_S)
    if timeout <= 0:
        raise ConfigError("--timeout must be positive")
    cfg = load_config(args)
    pid = _running_pid(cfg)
    if not pid:
        if _running_processor_pid(cfg):
            raise ConfigError("cannot confirm output because the collector is not running")
        print("msmonitor is not running")
        return EXIT_OK

    sock_path = _socket_path(cfg)
    if sock_path is None:
        raise ConfigError("collector socket file not found (pid={})".format(pid))
    _wait_for_stop(cfg, sock_path, timeout)

    render.print_result(
        [
            ("Output Dir", _started_output_dir(cfg)),
            ("Note", "Local processing and file exports finished"),
        ]
    )
    return EXIT_OK


def cmd_stop(args) -> int:
    """Shut down the collector.

    Deliver the stop config so running monitors stop, then reclaim the process with SIGTERM.
    Whether each rank receives the stop config depends on its own poll interval; to ensure all
    ranks receive it, run ``msmonitor collect stop`` first.
    """
    cfg = load_config(args)
    # stop clears the persisted config, so read output_dir first
    output_dir = _started_output_dir(cfg)
    processor_pid, pid, delivered = _stop_all(cfg)
    if not pid and not processor_pid:
        print("msmonitor is not running")
        return EXIT_OK

    rows = [("Output Dir", output_dir)] + _stopped_rows(processor_pid, pid)
    if pid and not delivered:
        rows.append(("Stop Config", "not delivered; training processes may keep collecting"))
    render.print_result(rows)
    return EXIT_OK
