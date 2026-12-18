# Copyright (c) 2026 Huawei Technologies Co.,Ltd.
# MindStudio is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Configuration model and shared runtime paths for the msmonitor CLI.

配置来自命令行参数和可选的共享接入目录。状态目录下的运行时
文件名常量与路径工具也放在这里，供 CLI 与 collector/processor 子进程共用。
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import signal
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Sequence
from urllib.parse import quote, urlsplit

# 采集数据只导出 Jsonl，仅支持这些类型。
JSONL_EXPORTABLE_KINDS = (
    "Marker",
    "Kernel",
    "API",
    "Communication",
    "AclAPI",
    "NodeAPI",
    "RuntimeAPI",
)
# 产物去向：trace 落盘到 output_dir，metric 上报数据中心
MONITOR_TARGETS = ("trace", "metric")
ROTATE_LINES_MIN = 100
ROTATE_LINES_MAX = 500000
ROTATE_FILES_MIN = 2
JSONL_ROTATE_LOG_LINES_DEFAULT = 100000
JSONL_ROTATE_LOG_FILES_DEFAULT = 10
# 与 dyno npu-monitor 的 validate_string_max_len 保持一致
STRING_MAX_LEN = 1024

# 状态目录及其运行时文件，CLI 与 collector/processor 共用同一份定义
DEFAULT_STATE_DIR = "~/.msmonitor"
READY_FILE = ".ready"
SOCKET_FILE = ".socket"
CONFIG_FILE = ".config.json"
PROCESSOR_PID_FILE = ".processor.pid"
TRACE_FLUSH_FILE = ".trace-flush"
ENROLLMENT_DIR = Path("/etc/msmonitor/enrollment")


def state_file(state_dir: str, name: str) -> Path:
    """Return ``<state_dir>/<name>`` with ``~`` expanded."""
    return Path(os.path.expanduser(state_dir)) / name


def remove_state_files(state_dir: str, names: Sequence[str]) -> None:
    """Remove runtime files, ignoring files that are already gone."""
    for name in names:
        try:
            state_file(state_dir, name).unlink()
        except OSError:
            pass


def install_stop_signals() -> threading.Event:
    """Set up SIGTERM/SIGINT handlers and return the event they set."""
    stop = threading.Event()

    def _on_signal(signum, frame):  # noqa: ARG001 - signal 签名固定
        stop.set()

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)
    return stop


class ConfigError(Exception):
    """Raised when the resolved configuration is not usable."""


def split_csv(value: Any) -> List[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(item).strip() for item in value if str(item).strip()]
    return [item.strip() for item in str(value).split(",") if item.strip()]


def normalize_monitor_target(value: Any) -> List[str]:
    """把 trace/metric 归一化成小写并去重，拒绝未知去向。"""
    targets = []
    for item in split_csv(value):
        target = item.lower()
        if target not in MONITOR_TARGETS:
            raise ConfigError(
                "unsupported monitor target: {!r}, expected one of: {}".format(item, ", ".join(MONITOR_TARGETS))
            )
        if target not in targets:
            targets.append(target)
    if not targets:
        raise ConfigError("--monitor-target must not be empty")
    return targets


@dataclass
class MonitorConfig:
    job_id: str = ""

    state_dir: str = ""
    output_dir: str = ""

    activity_kind: List[str] = field(default_factory=lambda: ["Marker", "Communication", "Kernel"])
    # 上报周期固定 60 秒，与 dyno 的默认值一致；CLI 不再提供 --report-interval-s，
    # 训练侧把它当必填键接收，固定值由 build_reply 下发。
    report_interval_s: int = 60
    duration_s: float = 0.0
    json_rotate_log_lines: int = JSONL_ROTATE_LOG_LINES_DEFAULT
    json_rotate_log_files: int = JSONL_ROTATE_LOG_FILES_DEFAULT
    # 数据处理阶段的 trace 产物切分：每个 trace 文件包含的 step 数、保留的 trace 文件数。
    trace_steps_per_file: int = 5
    trace_keep_files: int = 100

    # 默认同时输出 trace 与 metric；只写其中一个表示只输出该项。
    monitor_target: List[str] = field(default_factory=lambda: ["trace", "metric"])
    remote_write_url: str = ""
    token_file: str = ""
    ca_file: str = ""

    @property
    def job_dir(self) -> Path:
        # Keep the original ID for metrics and encode it as a single directory name.
        if not self.job_id:
            raise ConfigError("missing required argument: --job-id")
        name = quote(self.job_id, safe="")
        if name in (".", ".."):
            name = name.replace(".", "%2E")
        if len(name) > 255:
            name = "%job-" + hashlib.sha256(self.job_id.encode()).hexdigest()
        return Path(self.output_dir) / name

    @property
    def jsonl_dir(self) -> Path:
        return self.job_dir / "jsonl"

    @property
    def trace_dir(self) -> Path:
        return self.job_dir / "trace"


def _apply_values(cfg: MonitorConfig, values: Dict[str, Any]) -> None:
    for key, value in values.items():
        if value is None:
            continue
        try:
            if key == "activity_kind":
                cfg.activity_kind = split_csv(value)
            elif key == "duration_s":
                cfg.duration_s = float(value)
            elif key == "monitor_target":
                cfg.monitor_target = normalize_monitor_target(value)
            elif key in (
                "json_rotate_log_lines",
                "json_rotate_log_files",
                "trace_steps_per_file",
                "trace_keep_files",
            ):
                setattr(cfg, key, int(value))
            else:
                setattr(cfg, key, str(value))
        except (TypeError, ValueError):
            raise ConfigError("invalid value for {}: {!r}".format(key, value))


def resolve(cli_values: Dict[str, Any]) -> MonitorConfig:
    """Merge built-in defaults and command line values."""
    cfg = MonitorConfig()
    _apply_values(cfg, cli_values)
    return cfg


def validate_output(cfg: MonitorConfig) -> None:
    """校验并规范化进程级参数（output_dir / state_dir）。"""
    if not cfg.output_dir:
        raise ConfigError("missing required argument: --output-dir")

    output_path = Path(cfg.output_dir).expanduser().resolve()
    state_path = Path(cfg.state_dir).expanduser().resolve()
    if state_path in (output_path, output_path / cfg.job_dir.name):
        raise ConfigError("output directory must not be the msmonitor state directory")

    # reply 是逐行 KEY=VALUE，值里出现 '=' 或换行会把整条配置解析坏
    if any(ch in str(output_path) for ch in "=\n\r"):
        raise ConfigError("--output-dir must not contain '=' or line breaks")
    cfg.output_dir = str(output_path)
    cfg.state_dir = str(state_path)


def _require_readable_file(option: str, value: str) -> None:
    """校验凭证/证书参数指向可读且非空的文件，避免拉起进程后才在原生侧失败。"""
    path = Path(value).expanduser()
    try:
        if not path.is_file():
            raise ConfigError("{} must point to a readable file: {}".format(option, value))
        if path.stat().st_size == 0:
            raise ConfigError("{} must not point to an empty file: {}".format(option, value))
        with path.open("rb"):
            pass
    except OSError as error:
        raise ConfigError("{} must point to a readable file: {}".format(option, value)) from error


def validate_collector(cfg: MonitorConfig) -> None:
    """校验 collector 侧参数。"""
    if "metric" in cfg.monitor_target:
        missing = [name for name, value in (("--remote-write-url", cfg.remote_write_url),) if not value]
        if missing:
            raise ConfigError("--monitor-target metric requires: {}".format(", ".join(missing)))
        try:
            endpoint = urlsplit(cfg.remote_write_url)
            valid_endpoint = endpoint.scheme in ("https", "http") and endpoint.hostname and endpoint.username is None
            port = endpoint.port
            if endpoint.scheme == "http" and (cfg.token_file or cfg.ca_file):
                raise ConfigError("Use HTTPS when providing a token or CA file")
        except ValueError:
            valid_endpoint = False
            port = None
        if not valid_endpoint or port == 0 or any(ch.isspace() for ch in cfg.remote_write_url):
            raise ConfigError("--remote-write-url must be an HTTP or HTTPS URL without embedded credentials")
        if endpoint.path in ("", "/") and not cfg.token_file:
            if "?" in cfg.remote_write_url or "#" in cfg.remote_write_url:
                raise ConfigError("A dedicated center address cannot include a query or fragment")
            cfg.remote_write_url = cfg.remote_write_url.rstrip("/") + "/insert/10/prometheus/api/v1/write"
        if cfg.token_file:
            _require_readable_file("--token-file", cfg.token_file)
        if cfg.ca_file:
            _require_readable_file("--ca-file", cfg.ca_file)
    if cfg.trace_steps_per_file < 0:
        raise ConfigError("--trace-steps-per-file must not be negative")
    if cfg.trace_keep_files < 0:
        raise ConfigError("--trace-keep-files must not be negative")


def _https_host_port(url: str) -> tuple[str, int]:
    if not isinstance(url, str):
        raise ValueError("Expected an HTTPS URL string")
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username is not None or parsed.port == 0:
        raise ValueError("Expected an HTTPS endpoint")
    if parsed.query or parsed.fragment or "?" in url or "#" in url:
        raise ValueError("Unexpected URL query or fragment")
    return parsed.hostname, parsed.port or 443


def apply_shared_enrollment(cfg: MonitorConfig) -> None:
    """Fill the center settings for an address-only metric startup."""
    if "metric" not in cfg.monitor_target or cfg.token_file:
        return
    if not ENROLLMENT_DIR.exists():
        return
    manifest_path = ENROLLMENT_DIR / "client.json"
    if not manifest_path.is_file():
        raise ConfigError(f"Shared enrollment requires {manifest_path}. Check the mount and start the center first")
    address = cfg.remote_write_url

    try:
        endpoint = _https_host_port(address)
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        origin = manifest["origin"]
        tenant = manifest["tenant"]
        write_url = manifest["remote_write_url"]
        if manifest["version"] != 1 or not isinstance(manifest["has_ca"], bool):
            raise ValueError("Unsupported enrollment manifest")
        if urlsplit(address).path not in ("", "/") and address != write_url:
            raise ValueError("Enrollment does not match --remote-write-url")
        if (
            _https_host_port(origin) != endpoint
            or urlsplit(origin).path not in ("", "/")
            or _https_host_port(write_url) != endpoint
            or not re.fullmatch(r"0|[1-9][0-9]{0,9}", tenant)
            or urlsplit(write_url).path != f"/insert/{tenant}/prometheus/api/v1/write"
        ):
            raise ValueError("Enrollment does not match the requested center or write tenant")
    except (OSError, ValueError, TypeError, KeyError):
        raise ConfigError(
            f"Cannot use shared enrollment at {ENROLLMENT_DIR}: check the mounted files and HTTPS address"
        ) from None

    write_token = ENROLLMENT_DIR / "write.token"
    ca_file = ENROLLMENT_DIR / "ca.pem"
    required = [write_token]
    if manifest["has_ca"] and not cfg.ca_file:
        required.append(ca_file)
    for path in required:
        if not path.is_file() or not os.access(path, os.R_OK):
            raise ConfigError(f"Shared enrollment file is missing or unreadable: {path}")

    cfg.remote_write_url = write_url
    cfg.token_file = str(write_token)
    if manifest["has_ca"] and not cfg.ca_file:
        cfg.ca_file = str(ca_file)


def validate_collect(cfg: MonitorConfig) -> None:
    """校验采集侧参数。"""
    if not cfg.activity_kind:
        raise ConfigError("--mspti-activity-kind must not be empty")

    if not math.isfinite(cfg.duration_s) or cfg.duration_s < 0:
        raise ConfigError("--duration must be finite and non-negative")

    # 采集导出固定为 Jsonl，只支持可导出文本流的类型
    unsupported = [kind for kind in cfg.activity_kind if kind not in JSONL_EXPORTABLE_KINDS]
    if unsupported:
        raise ConfigError("unsupported activity type(s): {}".format(", ".join(unsupported)))

    if not ROTATE_LINES_MIN <= cfg.json_rotate_log_lines <= ROTATE_LINES_MAX:
        raise ConfigError("--json-rotate-log-lines must be within [{}, {}]".format(ROTATE_LINES_MIN, ROTATE_LINES_MAX))

    if cfg.json_rotate_log_files != -1 and cfg.json_rotate_log_files < ROTATE_FILES_MIN:
        raise ConfigError("--json-rotate-log-files must be -1 (no cleanup) or at least {}".format(ROTATE_FILES_MIN))

    # Trace and metric export both use Marker records to identify training steps.
    if "Marker" not in cfg.activity_kind:
        cfg.activity_kind.append("Marker")


def validate(cfg: MonitorConfig) -> None:
    """Validate the resolved configuration, raising ConfigError on errors."""
    validate_output(cfg)
    validate_collect(cfg)
    validate_collector(cfg)
