# -------------------------------------------------------------------------
# This file is part of the MindStudio project.
# Copyright (c) 2026 Huawei Technologies Co.,Ltd.
#
# MindStudio is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#
#          http://license.coscl.org.cn/MulanPSL2
#
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.
# -------------------------------------------------------------------------

"""Processor configuration, native callbacks and collection stop behavior."""

import gzip
import io
import json
import logging
import os
import signal
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "plugin"))

from msmonitor_cli import commands, config, main, processor  # noqa: E402
from msmonitor_cli.config import ConfigError, MonitorConfig  # noqa: E402


class ProcessorMainTest(unittest.TestCase):
    """数据处理子进程入口：参数到扩展 dict 的映射与 start/stop 生命周期。"""

    def setUp(self):
        super().setUp()
        root = logging.getLogger()
        self._root_handlers = list(root.handlers)
        self._root_level = root.level

    def tearDown(self):
        # main() 里的 basicConfig 只在首次调用时生效，恢复 root handlers/level，
        # 防止日志配置跨用例泄漏影响后续断言
        root = logging.getLogger()
        for handler in list(root.handlers):
            if handler not in self._root_handlers:
                root.removeHandler(handler)
        root.setLevel(self._root_level)
        super().tearDown()

    @staticmethod
    def _parse(argv):
        return processor._build_parser().parse_args(argv)

    def test_output_dir_should_be_required_when_parsed(self):
        with mock.patch("sys.stderr", new_callable=io.StringIO):
            with self.assertRaises(SystemExit):
                self._parse([])

    def test_config_should_isolate_input_and_local_outputs_by_job(self):
        doc = processor._config(self._parse(["--output-dir", "/data/out", "--job-id", "team/train"]))
        job_dir = Path("/data/out/team%2Ftrain")
        self.assertEqual(Path(doc["input_dir"]), job_dir / "jsonl")
        self.assertEqual(Path(doc["trace_dir"]), job_dir / "trace")
        self.assertEqual(Path(doc["metric_dir"]), job_dir / "metric")
        self.assertEqual(doc["job_id"], "team/train")
        self.assertEqual(
            set(doc),
            {
                "input_dir",
                "trace_dir",
                "job_id",
                "enable_trace",
                "enable_metric",
                "metric_dir",
                "metric_step_per_file",
                "compress",
                "trace_steps_per_file",
                "trace_keep_files",
                "remote_write_url",
                "token_file",
                "ca_file",
            },
        )

    def test_config_should_use_monitorconfig_defaults_when_absent(self):
        defaults = MonitorConfig()
        doc = processor._config(self._parse(["--output-dir", "/d", "--job-id", "job-1"]))
        self.assertEqual(doc["trace_steps_per_file"], defaults.trace_steps_per_file)
        self.assertEqual(doc["trace_keep_files"], defaults.trace_keep_files)
        self.assertEqual(doc["metric_step_per_file"], defaults.metric_step_per_file)
        self.assertTrue(doc["enable_trace"])
        self.assertTrue(doc["enable_metric"])

    def _run_main(self, fake_ipc, argv=None, state_dir=None):
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(processor, "DEFAULT_STATE_DIR", state_dir or tmp),
            mock.patch.dict(sys.modules, {"msmonitor_cli.msmonitor_cli_C": fake_ipc}),
            mock.patch("sys.stdout", new_callable=io.StringIO),
            mock.patch("sys.stderr", new_callable=io.StringIO),
        ):
            return processor.main(argv or ["--output-dir", "/d", "--job-id", "job-1"])

    def test_collect_stop_waits_for_clients_and_both_exporters(self):
        ipc = mock.Mock()
        ipc.process_poll_group_request.return_value = False
        ipc.process_poll_output_flush.side_effect = ["", "ok"]
        replies = [(True, "ok pending=2"), (True, "ok pending=0"), (True, "ok pending=0")]

        def advance(_):
            if send.call_count == 1:
                self.assertEqual(list(Path(state_dir).iterdir()), [])
                return
            sleep.side_effect = None
            stop_signal.return_value.is_set.side_effect = [False, False, True]
            self.assertEqual(self._run_main(ipc, state_dir=state_dir), 0)

        with (
            tempfile.TemporaryDirectory() as state_dir,
            mock.patch.object(commands, "DEFAULT_STATE_DIR", state_dir),
            mock.patch.object(commands, "_running_pid", return_value=123),
            mock.patch.object(commands, "_running_processor_pid", return_value=os.getpid()),
            mock.patch.object(commands, "_socket_path", return_value="/collector.sock"),
            mock.patch.object(commands, "_send_ctrl", side_effect=replies) as send,
            mock.patch.object(commands.render, "print_result"),
            mock.patch.object(processor, "install_stop_signals") as stop_signal,
            mock.patch.object(processor.time, "sleep", side_effect=advance) as sleep,
        ):
            self.assertEqual(commands.cmd_collect_stop(SimpleNamespace()), commands.EXIT_OK)
            stop_id = send.call_args_list[0].args[1]["stop_id"]
            self.assertEqual(send.call_args.args[1], {"stop_status": stop_id, "complete": True})
            ipc.process_request_output_flush.assert_called_once_with()
            self.assertEqual(ipc.process_poll_output_flush.call_count, 2)
            self.assertEqual(list(Path(state_dir).iterdir()), [])

    def test_collect_stop_requires_collector_and_bounds_socket_wait(self):
        with (
            mock.patch.object(commands, "_running_pid", side_effect=[None, 123]),
            mock.patch.object(commands, "_running_processor_pid", return_value=456),
            mock.patch.object(commands, "_socket_path", return_value="/collector.sock"),
            mock.patch.object(commands, "_send_ctrl", return_value=(True, "ok pending=1 rank=3 pid=137")) as send,
        ):
            with self.assertRaisesRegex(ConfigError, "collector is not running"):
                commands.cmd_collect_stop(SimpleNamespace())
            send.assert_not_called()
            with mock.patch.object(commands.time, "monotonic", side_effect=[0, 0.75, 1]):
                with self.assertRaisesRegex(ConfigError, "timed out.*training clients.*rank=3 pid=137"):
                    commands.cmd_collect_stop(SimpleNamespace(timeout=1))
            self.assertEqual(send.call_args.args[2], 0.25)

    def test_collect_stop_reports_timeout_or_failed_output_and_cleans_requests(self):
        with (
            tempfile.TemporaryDirectory() as state_dir,
            mock.patch.object(commands, "DEFAULT_STATE_DIR", state_dir),
            mock.patch.object(commands, "_running_pid", return_value=123),
            mock.patch.object(commands, "_running_processor_pid", return_value=456) as running,
            mock.patch.object(commands, "_socket_path", return_value="/collector.sock"),
            mock.patch.object(commands, "_send_ctrl", return_value=(True, "ok pending=0")) as send,
        ):
            with self.assertRaisesRegex(ConfigError, "positive"):
                commands.cmd_collect_stop(SimpleNamespace(timeout=0))
            send.assert_not_called()
            with mock.patch.object(commands.time, "monotonic", side_effect=[0, 0, 2]):
                with self.assertRaisesRegex(ConfigError, "timed out.*processor"):
                    commands.cmd_collect_stop(SimpleNamespace(timeout=1))
            self.assertEqual(list(Path(state_dir).iterdir()), [])
            running.side_effect = [456, None]
            with self.assertRaisesRegex(ConfigError, "processor exited"):
                commands.cmd_collect_stop(SimpleNamespace())
            running.side_effect = None

            def fail_export(_):
                request = next(Path(state_dir).iterdir())
                (request / "done").write_text("Trace export failed for rank 7", encoding="utf-8")

            with mock.patch.object(commands.time, "sleep", side_effect=fail_export):
                with self.assertRaisesRegex(ConfigError, "rank 7"):
                    commands.cmd_collect_stop(SimpleNamespace())
            self.assertEqual(list(Path(state_dir).iterdir()), [])
            send.return_value = (True, "ok pending=0 MSPTI flush failed for rank=2 pid=100")

            def complete_export(_):
                request = next(Path(state_dir).iterdir())
                (request / "done").write_text("ok", encoding="utf-8")

            with mock.patch.object(commands.time, "sleep", side_effect=complete_export):
                with self.assertRaisesRegex(ConfigError, "MSPTI flush failed for rank=2 pid=100"):
                    commands.cmd_collect_stop(SimpleNamespace())
            self.assertTrue(send.call_args.args[1]["complete"])
            send.return_value = (False, "no collector")
            with self.assertRaisesRegex(ConfigError, "no collector"):
                commands.cmd_collect_stop(SimpleNamespace())

    def test_main_should_fail_when_extension_lacks_process_api(self):
        self.assertEqual(self._run_main(SimpleNamespace()), 1)

    def test_main_should_fail_when_start_rejected(self):
        ipc = SimpleNamespace(process_start=lambda _cfg: False, process_stop=lambda: None)
        self.assertEqual(self._run_main(ipc), 1)

    def test_main_should_fail_when_start_raises(self):
        def _boom(_cfg):
            raise RuntimeError("boom")

        ipc = SimpleNamespace(process_start=_boom, process_stop=lambda: None)
        self.assertEqual(self._run_main(ipc), 1)

    def test_main_should_escape_unencodable_message_when_output_is_not_utf8(self):
        # 日志文件编码装不下中文时，启动失败信息用转义输出，子进程不能因此带着 traceback 退出
        def _boom(_cfg):
            raise RuntimeError("启动失败")

        ipc = SimpleNamespace(process_start=_boom, process_stop=lambda: None)
        raw = io.BytesIO()
        stream = io.TextIOWrapper(raw, encoding="ascii")
        handler = logging.StreamHandler(stream)
        logging.getLogger().addHandler(handler)
        try:
            with (
                tempfile.TemporaryDirectory() as tmp,
                mock.patch.object(processor, "DEFAULT_STATE_DIR", tmp),
                mock.patch.dict(sys.modules, {"msmonitor_cli.msmonitor_cli_C": ipc}),
                mock.patch("sys.stdout", new=stream),
                mock.patch("sys.stderr", new=stream),
            ):
                self.assertEqual(processor.main(["--output-dir", "/d", "--job-id", "job-1"]), 1)
                stream.flush()
        finally:
            logging.getLogger().removeHandler(handler)
        self.assertIn(b"\\u542f\\u52a8", raw.getvalue())

    def test_metric_step_per_file_is_a_positive_local_only_option(self):
        self.assertEqual(MonitorConfig().metric_step_per_file, 10)
        for target, url in (("trace", None), ("metric", "https://center/write")):
            with self.assertRaisesRegex(ConfigError, "requires local metric output"):
                commands.load_config(
                    SimpleNamespace(monitor_target=target, remote_write_url=url, metric_step_per_file=3)
                )
        for count in (0, -1):
            cfg = commands.load_config(
                SimpleNamespace(monitor_target="metric", metric_dir="/metrics", metric_step_per_file=count)
            )
            with self.assertRaisesRegex(ConfigError, "--metric-step-per-file must be positive"):
                config.validate_collector(cfg)

    def test_default_and_custom_local_paths_survive_start_and_processor_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = ["start", "--output-dir", tmp, "--job-id", "team/job", "--metric-step-per-file", "3"]
            for extra, expected in (
                ([], Path(tmp) / "team%2Fjob" / "metric"),
                (["--metric-dir", tmp], Path(tmp) / "team%2Fjob"),
            ):
                cfg = commands.load_config(main.build_parser().parse_args(base + extra))
                cfg.state_dir = tmp
                commands._write_started_config(cfg)
                saved = config.resolve(commands._read_started_config(cfg))
                doc = processor._config(self._parse(commands._processor_argv(saved)[3:]))
                self.assertEqual(Path(doc["metric_dir"]), expected)
                self.assertEqual(doc["metric_step_per_file"], 3)

    def test_trace_only_and_remote_do_not_install_local_metric_writer(self):
        for extra in (["--monitor-target", "trace"], ["--remote-write-url", "https://center/write"]):
            args = self._parse(["--output-dir", "/data", "--job-id", "job", *extra])
            doc = processor._config(args)
            processor._configure_output(doc)
            self.assertEqual(doc["metric_dir"], "")
            self.assertNotIn("metric_write", doc)
            self.assertIn("trace_write", doc)

    def test_processor_rejects_invalid_metric_args_directly(self):
        for extra in (["--token-file", "/t"], ["--metric-dir", "/m", "--remote-write-url", "https://c/w"]):
            with self.assertRaisesRegex(ConfigError, "--remote-write-url"):
                processor._config(self._parse(["--output-dir", "/data", "--job-id", "job", *extra]))

    def test_processor_publishes_complete_metric_batches_by_default_and_tail_on_stop(self):
        callbacks = {}

        def write_steps(rank, first, last):
            data = "".join(json.dumps([rank, step]) + "\n" for step in range(first, last + 1))
            callbacks["metric_write"](rank, first, last, data.encode())

        def start(cfg):
            callbacks.update(cfg)
            self.assertEqual(cfg["metric_step_per_file"], 2)
            for rank in range(2):
                cfg["prepare_output"](rank)
                write_steps(rank, 1, 2)
                cfg["trace_write"](rank, 1, 3, lambda write, r=rank: write(json.dumps({"rank": r}).encode()))
            write_steps(0, 3, 3)
            self.assertEqual(read_rows(0), [[0, 1], [0, 2], [0, 3]])
            self.assertEqual(read_rows(1), [[1, 1], [1, 2]])
            return True

        def read_rows(rank):
            paths = sorted(metrics.glob(f"step_*/rank_{rank}/metric.jsonl"))
            return [json.loads(line) for path in paths for line in path.read_bytes().splitlines()]

        ipc = SimpleNamespace(process_start=start, process_stop=lambda: write_steps(1, 3, 3))
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(processor, "install_stop_signals") as stop:
            stop.return_value.is_set.return_value = True
            metrics = Path(tmp) / "job/metric"
            args = ["--output-dir", tmp, "--job-id", "job", "--metric-step-per-file", "2"]
            self.assertEqual(self._run_main(ipc, args), 0)
            self.assertEqual({p.name for p in metrics.glob("step_*")}, {"step_1_2", "step_3"})
            for rank in range(2):
                self.assertEqual(read_rows(rank), [[rank, step] for step in (1, 2, 3)])
                path = Path(tmp) / f"job/trace/step_1_3/rank_{rank}/trace.json.gz"
                self.assertEqual(json.loads(gzip.decompress(path.read_bytes())), {"rank": rank})

    def test_main_should_start_then_stop_when_signaled(self):
        called = {}
        handlers = {}

        def fake_start(cfg):
            called.update(cfg)
            return True

        def fake_stop():
            called["stopped"] = True

        def fake_signal(signum, handler):
            handlers[signum] = handler

        def fake_sleep(_seconds):
            # 主循环第一次 sleep 时触发 SIGTERM，验证退出后一定调用 process_stop
            handlers[signal.SIGTERM](signal.SIGTERM, None)

        ipc = SimpleNamespace(process_start=fake_start, process_stop=fake_stop, process_poll_group_request=lambda: True)
        with (
            mock.patch.object(config.signal, "signal", side_effect=fake_signal),
            mock.patch.object(processor.time, "sleep", side_effect=fake_sleep),
            mock.patch.object(processor, "_socket_path", return_value="/collector.sock"),
            mock.patch.object(processor, "_send_ctrl", return_value=(True, "")) as send,
        ):
            self.assertEqual(self._run_main(ipc, ["--output-dir", "/data/x", "--job-id", "job-1"]), 0)
        send.assert_called_once_with("/collector.sock", {"group_request": True})
        self.assertEqual(Path(called["input_dir"]), Path("/data/x/job-1/jsonl"))
        self.assertTrue(called["stopped"])


if __name__ == "__main__":
    unittest.main()
