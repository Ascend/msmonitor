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

四个入口，职责按 dynolog daemon / npumonitor 划分：

* ``start``          拉起 collector（采集控制进程）与数据处理子进程，不下发采集配置
* ``stop``           下发停止配置后关闭 collector
* ``collect start``  下发采集配置，collector 不存在时自动拉起
* ``collect stop``   下发停止配置，collector 保持常驻

collector 与训练侧 PTA 监控进程的通信由 ``msmonitor_cli.collector`` 负责。

每条命令的结果统一由 ``render.print_result`` 输出为大 LOGO + 字段表格。
``start --follow`` 在拉起后保持终端附着，实时输出两个子进程的日志，
Ctrl+C 与 ``msmonitor stop`` 都会停止这两个进程。
"""

from __future__ import annotations

import json
import os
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

# 与 C++ Metadata{size_t size; char type[32];} 保持一致
METADATA_FMT = "=Q32s"
METADATA_SIZE = struct.calcsize(METADATA_FMT)
MAX_IPC_MESSAGE_SIZE = 4096
CTRL_TIMEOUT_S = 5.0
COLLECT_STOP_TIMEOUT_S = 300
STOP_POLL_INTERVAL_S = 0.2
# --follow 模式下读日志与探活之间的轮询间隔
FOLLOW_POLL_INTERVAL_S = 0.2

# 同一份启动参数用于状态文件和子进程命令行。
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
    # stop 不带任何参数，其余参数用默认值兜底
    return {
        **{key: getattr(args, key, None) for key in PROCESSOR_FIELDS},
        "activity_kind": getattr(args, "mspti_activity_kind", None),
        "json_rotate_log_lines": getattr(args, "json_rotate_log_lines", None),
        "json_rotate_log_files": getattr(args, "json_rotate_log_files", None),
    }


def load_config(args) -> MonitorConfig:
    cfg = resolve(_cli_values(args))
    # 单实例约束：状态目录固定，stop 无需任何参数即可定位
    cfg.state_dir = os.path.expanduser(DEFAULT_STATE_DIR)
    # 训练进程按各自的 cwd 解析该路径，必须固化成绝对路径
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
    """``/proc/<pid>/stat`` 里的进程状态字符；无 procfs 或读不到时返回 None。"""
    try:
        stat = Path("/proc/{}/stat".format(pid)).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    try:
        # 第二个字段是 comm，可能含空格和括号，状态取最后一个 ')' 之后
        return stat.rsplit(")", 1)[1].split()[0]
    except IndexError:
        return None


def _pid_alive(pid: int) -> bool:
    """进程是否仍在运行；已退出但尚未被父进程回收的僵尸进程视为已退出。

    ``os.kill(pid, 0)`` 对僵尸进程同样成功。``--follow`` 模式下 msmonitor 自己就是
    两个子进程的父进程，不区分僵尸态会让停止逻辑一直等待已退出的子进程。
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
    """非阻塞回收已退出的子进程；不是本进程的子进程时静默忽略。"""
    waitpid = getattr(os, "waitpid", None)
    wnohang = getattr(os, "WNOHANG", None)
    if pid is None or waitpid is None or wnohang is None:
        return
    try:
        waitpid(pid, wnohang)
    except OSError:
        pass


def _is_module_alive(pid: int, module: str) -> bool:
    """存活且确实是目标子进程：cmdline 校验，避免 pid 被复用时误判。"""
    if not _pid_alive(pid):
        return False
    try:
        cmdline = Path("/proc/{}/cmdline".format(pid)).read_bytes()
    except OSError:
        # 无 /proc 的环境退化为存活判断
        return True
    return module.encode() in cmdline


def _running_pid(cfg: MonitorConfig) -> Optional[int]:
    """返回存活 collector 的 pid；`.ready` 在 collector 退出时删除，因此不会被陈旧记录误导。"""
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
    """把 ``start`` 时的进程级参数落盘，供 ``collect start`` 复用。"""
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
    """已落盘的 output_dir，供不带该参数的命令展示；没有时返回 ``-``。"""
    saved = _read_started_config(cfg) or {}
    return saved.get("output_dir") or "-"


def _purge_runtime_files(cfg: MonitorConfig) -> None:
    remove_state_files(cfg.state_dir, (READY_FILE, SOCKET_FILE))


def _send_ctrl(path: Path, doc: Dict[str, Any], timeout: float = CTRL_TIMEOUT_S) -> Tuple[bool, str]:
    """直连 collector 的 UNIX socket 下发控制消息，等待 ack。

    帧格式与 PTA 侧一致：40 字节 Metadata + payload，type 固定为 ``ctrl``。
    返回 ``(是否成功, ack 文本)``：成功时 ack 是 collector 应答原文
    （``"ok"``、``"ok waiting"``、``"ok armed=N"`` 或 ``"ok pending=N"``）；失败时是失败原因，
    用于区分 socket 不存在、连接被拒、超时等不同修复方向。
    """
    payload = json.dumps(doc, ensure_ascii=False).encode("utf-8")
    if len(payload) > MAX_IPC_MESSAGE_SIZE:
        raise ConfigError("control message exceeds {} bytes".format(MAX_IPC_MESSAGE_SIZE))
    frame = struct.pack(METADATA_FMT, len(payload), b"ctrl") + payload

    client = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    try:
        # collector 回包走 C++ SetSocketAdress，其对抽象地址的 addrlen 是
        # 4 + strlen(name)，比 POSIX 惯例多一个 '\0'。Python bind 默认按
        # 3 + strlen(name) 注册名字，长度差 1 会导致内核按名字精确匹配失败，
        # ack 永远到不了。这里显式补一个 '\0' 对齐 C++ 的 addrlen。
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
    """构造回给 PTA 监控进程的 KEY=VALUE 文本（MSPTI Monitor 采集）。

    PTA 侧 ConfigContext 用 ``is_valid`` 判定配置有效、用 ``NPU_MONITOR_START``
    判定 monitor 分支；C++ InputParser 要求布尔量是 true/false 字面量、
    REPORT_INTERVAL_S 是 uint32、EXPORT_TYPE 固定为 Jsonl（本 CLI 只落盘 Jsonl）。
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
    """构造停止采集的 KEY=VALUE 文本。

    与 start 的字段集保持一致：C++ InputParser 要求 7 个必需键齐全，
    缺任何一个都会被整条丢弃，stop 就静默不生效。
    """
    return (
        build_reply(cfg)
        .replace("NPU_MONITOR_START=true", "NPU_MONITOR_START=false")
        .replace("NPU_MONITOR_STOP=false", "NPU_MONITOR_STOP=true")
    )


def _validate(cfg: MonitorConfig) -> None:
    """全量校验，供测试与需要一次性校验两侧参数的场景使用。"""
    validate(cfg)


def _user_name() -> str:
    getuid = getattr(os, "getuid", None)
    if getuid is None:
        return os.environ.get("USERNAME") or "unknown"
    try:
        import pwd

        return pwd.getpwuid(getuid()).pw_name
    except (ImportError, KeyError):
        return str(getuid())


def _log_dir(cfg: MonitorConfig) -> Path:
    """日志目录：默认采集产物目录下的 log 子目录，可用 ``MSMONITOR_LOG_PATH`` 覆盖。"""
    override = os.environ.get("MSMONITOR_LOG_PATH", "").strip()
    return Path(os.path.expanduser(override)) if override else cfg.job_dir / "log"


def _log_path(cfg: MonitorConfig, name: str) -> Path:
    """本次拉起子进程要写的日志：``msmonitor_<name>.<host>.<user>.log.<时间>``。

    命名对齐训练侧 glog，每次 start 一个文件，避免多用户、多次运行混在同一个文件里。
    """
    stamp = time.strftime("%Y%m%d-%H%M%S")
    return _log_dir(cfg) / "msmonitor_{}.{}.{}.log.{}".format(name, _host_name(), _user_name(), stamp)


PRUNE_LOG_FILES = 5


def _prune_logs(log_dir: Path, name: str) -> None:
    """每次拉起都会新建日志，只保留最近 PRUNE_LOG_FILES 份，避免无限堆积。"""
    try:
        files = sorted(log_dir.glob("msmonitor_{}.*.log.*".format(name)))
    except OSError:
        return
    for old_file in files[:-PRUNE_LOG_FILES]:
        try:
            old_file.unlink()
        except OSError:
            pass


def _collector_log_path(cfg: MonitorConfig) -> Path:
    return _log_path(cfg, "collector")


def _spawn_detached(argv: List[str], log_path: Path) -> subprocess.Popen:
    """Start a detached child with stdout, stderr and native logs in the same directory."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ, MSMONITOR_LOG_PATH=str(log_path.parent))
    with open(log_path, "ab") as log:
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
    """建目录并复用仓内安全校验（拒绝软链目录）。"""
    # 延迟导入：IPCMonitor 包访问对外 API 时才加载扩展 .so，避免纯参数解析场景强依赖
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
    """确保 collector 存活，返回 ``(pid, 本次拉起用的日志路径)``。

    collector 已在运行时没有新日志，返回的路径为 None。日志路径必须由拉起方带回：
    日志文件名里主机名排在时间戳前面，按文件名排序在共享目录下会选到别人的日志。
    """
    pid = _running_pid(cfg)
    if pid:
        return pid, None

    _purge_runtime_files(cfg)
    log_path = _collector_log_path(cfg)
    _prune_logs(log_path.parent, "collector")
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
    """拉起数据处理子进程；启动失败只告警，不影响采集。

    返回 ``(pid, 本次拉起用的日志路径)``：processor 已在运行或拉起失败时 pid 为 None
    或无新日志。告警默认直接打到 stderr；传入 ``warnings`` 时改为追加到列表，由调用方
    在结果表格之后统一输出，保证 LOGO 始终排在最前面。
    """
    pid = _running_processor_pid(cfg)
    if pid:
        return pid, None

    log_path = _processor_log_path(cfg)
    _prune_logs(log_path.parent, "processor")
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
    """SIGTERM 后等待进程把已落盘数据处理完并自行退出，不强杀。

    数据完整性优先于退出速度：排空可能慢（NFS 写、网络阻塞），等待无上限，
    但先输出等待提示、超时后再告警一次，避免用户面对无输出的挂起无法判断。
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
    """等待数据处理子进程处理完并退出，返回被回收的 pid。"""
    pid = _running_processor_pid(cfg)
    if pid:
        _terminate(pid)
    try:
        _processor_pid_path(cfg).unlink()
    except OSError:
        pass
    return pid


class _LogTail:
    """增量读取一个子进程日志文件。

    文件尚未创建时先等待，出现后从头读；只返回完整行，残缺的行留在缓冲区，
    ``final=True`` 时把残留内容也吐出，保证进程退出后最后一行不丢。
    日志被截断或被 rename 后重建时，重新打开新文件从头读。
    """

    def __init__(self, name: str, path: Path) -> None:
        self.name = name
        self.path = path
        self._handle = None
        self._pending = b""

    def _replaced(self) -> bool:
        """路径上的文件已不是句柄指向的那个（rename/rotate 后重建）。"""
        try:
            current = os.stat(self.path)
            opened = os.fstat(self._handle.fileno())
        except OSError:
            # 路径不存在：文件被删但句柄仍可读，继续读完旧内容
            return False
        return (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino)

    def read_lines(self, final: bool = False) -> List[str]:
        try:
            if self._handle is not None and self._replaced():
                self._handle.close()
                self._handle = None
                self._pending = b""
            if self._handle is None:
                # 跟随期间保持打开：文件由子进程持续追加，不能用 with
                self._handle = open(self.path, "rb")  # noqa: SIM115  # pylint: disable=consider-using-with
            handle = self._handle
            if handle.tell() > os.fstat(handle.fileno()).st_size:
                # 日志被截断，从头再读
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
    """把各来源新增的日志行写到终端；所有进程退出后读完剩余内容再返回。"""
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
    """让 SIGTERM 与 Ctrl+C 走同一条停止路径；返回原 handler 供恢复。"""

    def _raise_interrupt(_signum, _frame):  # noqa: ARG001 - signal 签名固定
        raise KeyboardInterrupt

    try:
        return signal.signal(signal.SIGTERM, _raise_interrupt)
    except ValueError:
        # 非主线程无法注册信号处理
        return None


def _restore_interrupt_handler(previous: Optional[object]) -> None:
    if previous is None:
        return
    try:
        signal.signal(signal.SIGTERM, previous)
    except (TypeError, ValueError):
        pass


def _silence_stdout() -> None:
    """管道被下游关闭后把 stdout 指向 /dev/null，避免解释器退出时再次报错。"""
    try:
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
    except (AttributeError, OSError, ValueError):
        pass


def _stop_all(cfg: MonitorConfig) -> Tuple[Optional[int], Optional[int], bool]:
    """停止 collector 后等 processor 处理完退出，并清理运行时状态。

    返回 ``(processor pid, collector pid, 停止配置是否送达)``；对应进程未运行时 pid 为 None。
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
    """前台跟随 collector 与 processor 的日志；Ctrl+C 等价于 ``msmonitor stop``。

    日志路径由拉起方直接传入，不按文件名挑选：共享目录下按名字排序会跟到别人的日志。
    """
    tails = [_LogTail("collector", collector_log)]
    if processor_log is not None and processor_log.is_file():
        tails.append(_LogTail("processor", processor_log))

    out = sys.stdout
    color = render.supports_color(out)
    out.write(render.follow_header(color=color, unicode=render.supports_unicode(out)))
    out.flush()

    previous = _install_interrupt_handler()
    # 本进程是这两个子进程的父进程：跟随期间顺手回收已退出的子进程，避免僵尸态
    child_pids = [pid for pid in (_running_pid(cfg), _running_processor_pid(cfg)) if pid]

    def _alive() -> bool:
        for child_pid in child_pids:
            _reap(child_pid)
        return _running_pid(cfg) is not None or _running_processor_pid(cfg) is not None

    try:
        _stream_logs(tails, _alive, out, color)
    except KeyboardInterrupt:
        # Ctrl+C 只收尾：停掉两个子进程后直接退出，不再打印表格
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
        # 下游（如 `| head`）关闭了管道：只结束跟随，进程继续在后台运行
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
    """start 结果表格：进程级参数 + 两个子进程的 pid + 日志目录。

    日志只给目录，不给具体文件：文件名带主机名、用户名和时间戳，太长会折行，也不便复制。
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
    """拉起 collector（采集控制进程）与数据处理子进程，不下发采集配置。

    对应 ``dynolog daemon``：进程起来后对训练侧的 ``req`` 回空配置，
    PTA 侧解析为空 dict 直接跳过，不会开始采集；``msmonitor collect start``
    下发配置后才真正采集。首次拉起 collector 时参数落盘到 ``.config.json``，
    并原样透传给数据处理子进程。带 ``--follow`` 时拉起后转为前台跟随日志。
    """
    follow = bool(getattr(args, "follow", False))
    cfg = load_config(args)
    validate_output(cfg)

    if _running_pid(cfg):
        # start 只负责拉起一次：已有实例时只提示一行，不拉起或补齐任何进程；
        # 重复 start 不会产生新日志，带 --follow 也不接管，直接返回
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
    """下发采集配置，output_dir / job_id 复用 ``msmonitor start`` 的取值。"""
    cfg = load_config(args)
    if _running_pid(cfg) is None and _running_processor_pid(cfg) is None:
        # 与 stop / collect stop 保持一致：服务没起来就只提示一行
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
    if result != "ok" or detail:
        errors = [detail, result if result != "ok" else ""]
        raise ConfigError("collection ended with errors: " + ". ".join(filter(None, errors)))


def cmd_collect_stop(args) -> int:
    """等待本节点训练进程停止采集，processor 处理并写完尾批。"""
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
    """关闭 collector。

    先下发停止配置让已启动的 monitor 停下，再 SIGTERM 回收进程。各 rank 是否
    来得及拿到停止配置取决于自己的轮询间隔；要确保各 rank 都拿到，先执行
    ``msmonitor collect stop``。
    """
    cfg = load_config(args)
    # stop 会清掉落盘配置，output_dir 要先读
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
