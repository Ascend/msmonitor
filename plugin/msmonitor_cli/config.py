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

Configuration comes from command-line arguments and the optional shared enrollment
directory. Runtime file name constants and path helpers for the state directory also live
here, shared by the CLI and the collector/processor child processes.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import signal
import socket
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Sequence
from urllib.parse import quote, urlsplit

# Collected data is exported only as Jsonl; only these types are supported.
JSONL_EXPORTABLE_KINDS = (
    "Marker",
    "Kernel",
    "API",
    "Communication",
    "AclAPI",
    "NodeAPI",
    "RuntimeAPI",
)
# Trace is exported locally; Metric can be reported remotely or exported locally.
MONITOR_TARGETS = ("trace", "metric")
ROTATE_LINES_MIN = 100
ROTATE_LINES_MAX = 500000
ROTATE_FILES_MIN = 2
JSONL_ROTATE_LOG_LINES_DEFAULT = 100000
JSONL_ROTATE_LOG_FILES_DEFAULT = 10
# Keep consistent with validate_string_max_len in dyno npu-monitor
STRING_MAX_LEN = 1024

# State directory and its runtime files, shared by the CLI and collector/processor
DEFAULT_STATE_DIR = "~/.msmonitor"
READY_FILE = ".ready"
SOCKET_FILE = ".socket"
CONFIG_FILE = ".config.json"
PROCESSOR_PID_FILE = ".processor.pid"
OUTPUT_FLUSH_FILE = ".output-flush"
ENROLLMENT_DIR = Path("/etc/msmonitor/enrollment")


def state_file(state_dir: str, name: str) -> Path:
    """Return ``<state_dir>/<name>`` with ``~`` expanded."""
    return Path(os.path.expanduser(state_dir)) / name


def _host_name(fallback: str = "localhost") -> str:
    try:
        return socket.gethostname() or fallback
    except OSError:
        return fallback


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

    def _on_signal(signum, frame):  # noqa: ARG001 - signal signature is fixed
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
    """Normalize trace/metric to lowercase and deduplicate; reject unknown targets."""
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
    # Report interval is fixed at 60 seconds, matching the dyno default; the CLI no longer
    # exposes --report-interval-s, and the training side requires this key, so build_reply sends the fixed value.
    report_interval_s: int = 60
    duration_s: float = 0.0
    json_rotate_log_lines: int = JSONL_ROTATE_LOG_LINES_DEFAULT
    json_rotate_log_files: int = JSONL_ROTATE_LOG_FILES_DEFAULT
    trace_dir: str = ""
    trace_steps_per_file: int = 10
    trace_keep_files: int = 100
    metric_dir: str = ""
    metric_step_per_file: int = 10
    compress: str = "on"

    # By default both trace and metric are output; specifying only one outputs only that target.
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
    def local_targets(self) -> list[str]:
        return [target for target in self.monitor_target if target != "metric" or not self.remote_write_url]

    def export_dir(self, target: str) -> Path:
        """Custom roots group files by job. Default roots group each job's outputs by target."""
        root = getattr(self, f"{target}_dir")
        return Path(root) / self.job_dir.name if root else self.job_dir / target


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
                "metric_step_per_file",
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
    for target in MONITOR_TARGETS:
        if getattr(cfg, f"{target}_dir") and target not in cfg.monitor_target:
            raise ConfigError(f"--{target}-dir requires --monitor-target to include {target}")
    if cli_values.get("metric_step_per_file") is not None and "metric" not in cfg.local_targets:
        raise ConfigError("--metric-step-per-file requires local metric output")
    return cfg


def validate_output(cfg: MonitorConfig) -> None:
    """Validate collection and export directories to ensure child processes use absolute paths."""
    if not cfg.output_dir:
        raise ConfigError("missing required argument: --output-dir")

    output_path = Path(cfg.output_dir).expanduser().resolve()
    state_path = Path(cfg.state_dir).expanduser().resolve()
    if state_path in (output_path, output_path / cfg.job_dir.name):
        raise ConfigError("output directory must not be the msmonitor state directory")

    # reply is line-by-line KEY=VALUE; a '=' or newline in a value would break parsing of the whole config
    if any(ch in str(output_path) for ch in "=\n\r"):
        raise ConfigError("--output-dir must not contain '=' or line breaks")
    cfg.output_dir = str(output_path)
    cfg.state_dir = str(state_path)
    for target in cfg.local_targets:
        key = f"{target}_dir"
        directory = getattr(cfg, key)
        root = Path(directory).expanduser().absolute() if directory else cfg.job_dir
        if directory:
            setattr(cfg, key, str(root))
        if state_path in (root.resolve(), cfg.export_dir(target).resolve()):
            raise ConfigError(f"--{target}-dir must not be the msmonitor state directory")


def _readable_file_problem(value: str) -> str:
    """Return a user-facing reason when a credential/certificate path is unusable."""
    try:
        path = Path(value).expanduser()
    except (OSError, RuntimeError):
        return "expected a file, got an invalid path: {}".format(value)
    try:
        if not path.exists():
            return "expected a file, got no file: {}".format(value)
        if path.is_dir():
            return "expected a file, got a directory: {}".format(value)
        if not path.is_file():
            return "expected a file, got a non-regular file: {}".format(value)
        if path.stat().st_size == 0:
            return "expected a non-empty file, got an empty file: {}".format(value)
        with path.open("rb"):
            pass
    except OSError:
        return "expected a readable file, got an unreadable file: {}".format(value)
    return ""


def _require_readable_file(option: str, value: str) -> None:
    """Validate that a credential/certificate option points to a readable, non-empty file."""
    problem = _readable_file_problem(value)
    if problem:
        raise ConfigError("argument {}: {}".format(option, problem))


def validate_collector(cfg: MonitorConfig) -> None:
    """Validate collector-side parameters."""
    if "metric" not in cfg.monitor_target:
        if cfg.remote_write_url:
            raise ConfigError("--remote-write-url requires --monitor-target to include metric")
        if cfg.token_file or cfg.ca_file:
            raise ConfigError("--token-file and --ca-file require --monitor-target to include metric")
    if cfg.metric_dir and (cfg.remote_write_url or cfg.token_file or cfg.ca_file):
        raise ConfigError("--metric-dir cannot be used with --remote-write-url, --token-file or --ca-file")
    if not cfg.remote_write_url and (cfg.token_file or cfg.ca_file):
        raise ConfigError("--token-file and --ca-file require --remote-write-url")
    if "metric" in cfg.monitor_target and cfg.remote_write_url:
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
    if cfg.metric_step_per_file <= 0:
        raise ConfigError("--metric-step-per-file must be positive")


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
    if "metric" not in cfg.monitor_target or not cfg.remote_write_url or cfg.metric_dir or cfg.token_file:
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
    """Validate collection-side parameters."""
    if not cfg.activity_kind:
        raise ConfigError("--mspti-activity-kind must not be empty")

    if not math.isfinite(cfg.duration_s) or cfg.duration_s < 0:
        raise ConfigError("--duration must be finite and non-negative")

    # Collection export is fixed to Jsonl; only types that can be exported as text streams are supported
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
