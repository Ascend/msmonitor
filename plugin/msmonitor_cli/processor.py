# Copyright (c) 2026 Huawei Technologies Co.,Ltd.
# MindStudio is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""数据处理子进程入口。

``msmonitor start`` 以 ``sys.executable -m msmonitor_cli.processor`` 拉起本进程，
把作业目录和上报配置转交给编译进 ``msmonitor_cli_C`` 扩展的数据处理组件；
``msmonitor stop`` 通过 SIGTERM 通知本进程调用 ``process_stop`` 排空退出。

扩展侧约定（非阻塞）：

* ``process_start(config: dict)``  按 rank 起处理线程后立即返回；
* ``process_stop()``               置停止位并等待各 rank 线程退出。

input_dir 和 trace_dir 分别指向当前作业的 JSONL 输入目录和 Trace 输出目录。
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
import time
from typing import List, Optional

from .commands import _send_ctrl, _socket_path
from .config import (
    DEFAULT_STATE_DIR,
    TRACE_FLUSH_FILE,
    MonitorConfig,
    install_stop_signals,
    normalize_monitor_target,
    state_file,
)
from .render import harden_output

POLL_INTERVAL_S = 1.0
# 默认值只存于 MonitorConfig，避免 CLI / 子进程两处漂移
_DEFAULTS = MonitorConfig()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="msmonitor processor", allow_abbrev=False)
    parser.add_argument(
        "--output-dir",
        required=True,
        help="root directory for job outputs",
    )
    parser.add_argument("--job-id", required=True)
    parser.add_argument(
        "--trace-steps-per-file",
        type=int,
        default=_DEFAULTS.trace_steps_per_file,
        help="steps contained in each trace file",
    )
    parser.add_argument(
        "--trace-keep-files",
        type=int,
        default=_DEFAULTS.trace_keep_files,
        help="trace files to keep; older files are removed",
    )
    parser.add_argument("--remote-write-url", default=_DEFAULTS.remote_write_url)
    parser.add_argument("--token-file", default=_DEFAULTS.token_file)
    parser.add_argument("--ca-file", default=_DEFAULTS.ca_file)
    parser.add_argument(
        "--monitor-target",
        default=",".join(_DEFAULTS.monitor_target),
        help="output targets: trace writes files to --output-dir, metric reports to the data center",
    )
    return parser


def _config(args) -> dict:
    targets = normalize_monitor_target(args.monitor_target)
    cfg = MonitorConfig(output_dir=args.output_dir, job_id=args.job_id)
    return {
        "input_dir": str(cfg.jsonl_dir),
        "trace_dir": str(cfg.trace_dir),
        "job_id": args.job_id,
        "enable_trace": "trace" in targets,
        "enable_metric": "metric" in targets,
        "trace_steps_per_file": args.trace_steps_per_file,
        "trace_keep_files": args.trace_keep_files,
        "remote_write_url": args.remote_write_url,
        "token_file": args.token_file,
        "ca_file": args.ca_file,
    }


def main(argv: Optional[List[str]] = None) -> int:
    # 日志文件编码装不下中文时用转义代替抛异常，避免启动信息里的作业名让子进程直接退出
    # 两入口的日志初始化样板有意保持一致，屏蔽 duplicate-code
    # pylint: disable=duplicate-code
    harden_output(sys.stdout, sys.stderr)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    # pylint: enable=duplicate-code
    args = _build_parser().parse_args(argv)

    from msmonitor_cli import msmonitor_cli_C as ipc  # pylint: disable=no-name-in-module

    start = getattr(ipc, "process_start", None)
    stop = getattr(ipc, "process_stop", None)
    if start is None or stop is None:
        logging.error(
            "msmonitor_cli_C extension does not provide process_start/process_stop, data processing not started"
        )
        return 1

    stop_signal = install_stop_signals()

    try:
        config = _config(args)
        if not start(config):
            logging.error("failed to start data processing component: already running")
            return 1
    except Exception as exc:  # 参数不兼容或组件内部失败时给出明确日志
        logging.error("process_start failed: %s", exc)
        return 1

    # 把 start 传入的进程级参数一次性打进日志：排查"当时用的是哪套配置"只看这一行；
    # remote_write_url 可能带查询串，只记录是否配置。
    logging.info(
        "=== msmonitor processor start pid=%s input_dir=%s job_id=%s "
        "trace_steps_per_file=%s trace_keep_files=%s monitor_target=%s remote_write=%s ===",
        os.getpid(),
        config["input_dir"],
        args.job_id,
        args.trace_steps_per_file,
        args.trace_keep_files,
        args.monitor_target,
        "on" if args.remote_write_url else "off",
    )
    control = MonitorConfig(state_dir=os.path.expanduser(DEFAULT_STATE_DIR))
    flush_request = state_file(control.state_dir, TRACE_FLUSH_FILE)
    while not stop_signal.is_set():
        try:
            flush_request.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            logging.warning("could not consume trace flush request: %s", exc)
        else:
            ipc.process_request_trace_flush()
        if ipc.process_poll_group_request():
            path = _socket_path(control)
            ok, reason = _send_ctrl(path, {"group_request": True}) if path else (False, "collector unavailable")
            logging.info("group request: %s", "sent" if ok else reason)
        # 信号处理在主线程执行，用短 sleep 保证及时响应 SIGTERM
        time.sleep(POLL_INTERVAL_S)

    stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
