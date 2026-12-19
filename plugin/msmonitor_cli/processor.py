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

input_dir 为作业的原始 JSONL 目录，trace_dir 和 metric_dir 为各自启用的本地输出目录。
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
import time
from pathlib import Path

from .commands import PROCESSOR_FIELDS, _send_ctrl, _socket_path
from .config import (
    DEFAULT_STATE_DIR,
    OUTPUT_FLUSH_FILE,
    MonitorConfig,
    install_stop_signals,
    resolve,
    validate_collector,
)
from .output import RankOutputs
from .render import harden_output

POLL_INTERVAL_S = 1.0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="msmonitor processor", allow_abbrev=False)
    for field, options in PROCESSOR_FIELDS.items():
        parser.add_argument("--" + field.replace("_", "-"), **options)
    return parser


def _config(args) -> dict:
    cfg = resolve(vars(args))
    validate_collector(cfg)
    paths = {target: str(cfg.export_dir(target)) for target in cfg.local_targets}
    return {
        "input_dir": str(cfg.jsonl_dir),
        "trace_dir": paths.get("trace", ""),
        "metric_dir": paths.get("metric", ""),
        "job_id": cfg.job_id,
        "enable_trace": "trace" in cfg.monitor_target,
        "enable_metric": "metric" in cfg.monitor_target,
        "trace_steps_per_file": cfg.trace_steps_per_file,
        "trace_keep_files": cfg.trace_keep_files,
        "metric_step_per_file": cfg.metric_step_per_file,
        "compress": cfg.compress,
        "remote_write_url": cfg.remote_write_url,
        "token_file": cfg.token_file,
        "ca_file": cfg.ca_file,
    }


def _configure_output(config):
    metric, trace = config["metric_dir"], config["trace_dir"]
    if not (metric or trace):
        return

    output = RankOutputs(
        Path(metric) if metric else None,
        Path(trace) if trace else None,
        config["trace_keep_files"],
        config["compress"] == "on",
        remote_metric=config["enable_metric"] and not metric,
    )
    config["prepare_output"] = output.prepare
    if metric:
        config["metric_write"] = output.metric_write
    if trace:
        config["trace_write"] = output.trace_write


def main(argv: list[str] | None = None) -> int:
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
        _configure_output(config)
        if not start(config):
            logging.error("failed to start data processing component: already running")
            return 1
    except Exception as exc:  # 参数不兼容或组件内部失败时给出明确日志
        logging.error("process_start failed: %s", exc)
        return 1

    try:
        _serve(ipc, config, stop_signal)
    finally:
        stop()
    return 0


def _publish_flush_result(folders, result):
    for folder in folders:
        if not folder.exists():
            continue
        staging = folder / "result"
        staging.write_text(result, encoding="utf-8")
        staging.replace(folder / "done")


def _serve(ipc, config, stop_signal):
    # 把 start 传入的进程级参数一次性打进日志：排查"当时用的是哪套配置"只看这一行；
    # remote_write_url 可能带查询串，只记录是否配置。
    logging.info(
        "=== msmonitor processor start pid=%s input_dir=%s job_id=%s "
        "trace_steps_per_file=%s trace_keep_files=%s monitor_target=%s remote_write=%s ===",
        os.getpid(),
        config["input_dir"],
        config["job_id"],
        config["trace_steps_per_file"],
        config["trace_keep_files"],
        ",".join(target for target in ("trace", "metric") if config[f"enable_{target}"]),
        "on" if config["remote_write_url"] else "off",
    )
    control = MonitorConfig(state_dir=os.path.expanduser(DEFAULT_STATE_DIR))
    active = []
    state_dir = Path(control.state_dir)
    pattern = f"{OUTPUT_FLUSH_FILE}.{os.getpid()}.*"
    while not stop_signal.is_set():
        try:
            if not active:
                active = [
                    p
                    for p in state_dir.glob(pattern)
                    if p.is_dir() and not p.is_symlink() and not (p / "done").exists()
                ]
                if active:
                    ipc.process_request_output_flush()
            if active:
                result = ipc.process_poll_output_flush()
                if result:
                    _publish_flush_result(active, result)
                    active = []
                else:
                    active = [p for p in active if p.exists()]
        except OSError as exc:
            logging.warning("could not acknowledge output flush: %s", exc)
        if ipc.process_poll_group_request():
            path = _socket_path(control)
            ok, reason = _send_ctrl(path, {"group_request": True}) if path else (False, "collector unavailable")
            logging.info("group request: %s", "sent" if ok else reason)
        # 信号处理在主线程执行，用短 sleep 保证及时响应 SIGTERM
        time.sleep(POLL_INTERVAL_S)


if __name__ == "__main__":
    sys.exit(main())
