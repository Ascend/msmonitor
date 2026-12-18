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

"""msmonitor_cli 单测：参数映射、reply 报文组织、collector 内存状态、控制通道与
数据处理子进程生命周期。

运行：python -m unittest discover -s test/ut/python -p "test_msmonitor_cli.py"
"""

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

_PLUGIN_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", "plugin"))
sys.path.insert(0, _PLUGIN_DIR)

from msmonitor_cli import commands  # noqa: E402
from msmonitor_cli import main  # noqa: E402
from msmonitor_cli import config  # noqa: E402
from msmonitor_cli import processor  # noqa: E402
from msmonitor_cli import render  # noqa: E402
from msmonitor_cli import version  # noqa: E402
from msmonitor_cli.config import ConfigError, MonitorConfig  # noqa: E402


# PTA 侧 dyno_str_to_json 的等价实现：逐行 split("=")，只收两段
def _dyno_parse(payload: str) -> dict:
    out = {}
    for pair in payload.split("\n"):
        parts = pair.split("=")
        if len(parts) == 2:
            out[parts[0]] = parts[1].strip()
    return out


def _args(**kwargs):
    base = dict(
        job_id="job-1",
        output_dir=tempfile.gettempdir(),
        mspti_activity_kind=None,
        json_rotate_log_lines=None,
        json_rotate_log_files=None,
        remote_write_url=None,
        token_file=None,
        ca_file=None,
        monitor_target="trace",
    )
    base.update(kwargs)
    return SimpleNamespace(**base)


class ReplyFormatTest(unittest.TestCase):
    """reply 必须能被训练侧按 KEY=VALUE 解析并进入 monitor 分支。"""

    def _reply(self, **kwargs):
        cfg = commands.load_config(_args(**kwargs))
        commands._validate(cfg)
        return commands.build_reply(cfg)

    def test_reply_should_contain_required_keys_when_built(self):
        parsed = _dyno_parse(self._reply())
        for key in (
            "MSPTI_ACTIVITY_KIND",
            "REPORT_INTERVAL_S",
            "DURATION",
            "NPU_MONITOR_START",
            "NPU_MONITOR_STOP",
            "NPU_MONITOR_LOG_FILE",
            "NPU_MONITOR_EXPORT_TYPE",
        ):
            self.assertIn(key, parsed)
        self.assertEqual(parsed["is_valid"], "true")
        self.assertEqual(parsed["NPU_MONITOR_START"], "true")
        self.assertEqual(parsed["NPU_MONITOR_STOP"], "false")

    def test_activity_subset_includes_step_markers(self):
        for requested, expected in (
            ("Communication", "Communication,Marker"),
            ("Kernel,API", "Kernel,API,Marker"),
            ("Marker,Communication", "Marker,Communication"),
        ):
            with self.subTest(requested=requested):
                reply = _dyno_parse(self._reply(mspti_activity_kind=requested))
                self.assertEqual(reply["MSPTI_ACTIVITY_KIND"], expected)

    def test_reply_should_not_end_with_newline_when_built(self):
        # 尾部换行会产生一个空行，dyno_str_to_json 虽会跳过，但报文应与 dyno 保持一致
        self.assertFalse(self._reply().endswith("\n"))

    def test_log_file_should_use_job_jsonl_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            parsed = _dyno_parse(self._reply(output_dir=tmp))
        self.assertEqual(Path(parsed["NPU_MONITOR_LOG_FILE"]), Path(tmp).resolve() / "job-1" / "jsonl")

    def test_rotate_should_send_default_limits_when_not_specified(self):
        parsed = _dyno_parse(self._reply())
        self.assertEqual(parsed["JSONL_ROTATE_LOG_LINES"], "100000")
        self.assertEqual(parsed["JSONL_ROTATE_LOG_FILES"], "10")

    def test_rotate_should_disable_cleanup_when_requested(self):
        parsed = _dyno_parse(self._reply(json_rotate_log_files=-1))
        self.assertEqual(parsed["JSONL_ROTATE_LOG_FILES"], "-1")

    def test_rotate_should_render_given_values_when_specified(self):
        parsed = _dyno_parse(self._reply(json_rotate_log_lines=5000, json_rotate_log_files=3))
        self.assertEqual(parsed["JSONL_ROTATE_LOG_LINES"], "5000")
        self.assertEqual(parsed["JSONL_ROTATE_LOG_FILES"], "3")

    def test_export_type_should_be_jsonl_when_built(self):
        parsed = _dyno_parse(self._reply())
        self.assertEqual(parsed["NPU_MONITOR_EXPORT_TYPE"], "Jsonl")

    def test_stop_reply_should_flip_monitor_flags_when_built(self):
        cfg = commands.load_config(_args())
        commands._validate(cfg)
        parsed = _dyno_parse(commands.build_stop_reply(cfg))
        self.assertEqual(parsed["NPU_MONITOR_START"], "false")
        self.assertEqual(parsed["NPU_MONITOR_STOP"], "true")
        # 停止配置同样要过训练侧 7 个必填键校验
        for key in (
            "MSPTI_ACTIVITY_KIND",
            "REPORT_INTERVAL_S",
            "DURATION",
            "NPU_MONITOR_LOG_FILE",
            "NPU_MONITOR_EXPORT_TYPE",
        ):
            self.assertIn(key, parsed)

    def test_every_line_should_be_parsable_when_built(self):
        lines = self._reply().split("\n")
        self.assertTrue(all(line.count("=") == 1 for line in lines), lines)


class ValidateTest(unittest.TestCase):
    def _validate(self, **kwargs):
        cfg = commands.load_config(_args(**kwargs))
        commands._validate(cfg)

    @staticmethod
    def _credential_files(tmp):
        """造一份可读的非空 token/CA 文件，供凭证类参数校验使用。"""
        token = Path(tmp) / "write.token"
        token.write_text("secret\n", encoding="utf-8")
        ca = Path(tmp) / "ca.pem"
        ca.write_text("-----BEGIN CERTIFICATE-----\n", encoding="utf-8")
        return str(token), str(ca)

    def test_validate_should_reject_memory_when_given(self):
        with self.assertRaises(ConfigError):
            self._validate(mspti_activity_kind="Memory")

    def test_validate_should_reject_non_exportable_kinds_when_given(self):
        for kind in ("Memory", "MemSet", "MemCpy", "Hccl"):
            with self.assertRaises(ConfigError):
                self._validate(mspti_activity_kind=kind)

    def test_validate_should_reject_empty_activity_when_given(self):
        with self.assertRaises(ConfigError):
            self._validate(mspti_activity_kind="")

    def test_validate_should_reject_output_dir_when_absent(self):
        with self.assertRaises(ConfigError):
            self._validate(output_dir="")

    def test_validate_rejects_job_directory_matching_state_directory(self):
        cfg = MonitorConfig(output_dir=tempfile.gettempdir(), job_id=".msmonitor")
        cfg.state_dir = str(Path(cfg.output_dir) / ".msmonitor")
        with self.assertRaises(ConfigError):
            config.validate_output(cfg)

    def test_validate_should_reject_output_dir_when_contains_equals(self):
        with self.assertRaises(ConfigError):
            self._validate(output_dir=os.path.join(tempfile.gettempdir(), "a=b"))

    def test_validate_should_reject_rotate_lines_when_out_of_range(self):
        with self.assertRaises(ConfigError):
            self._validate(json_rotate_log_lines=99)

    def test_local_metric_ignores_shared_enrollment_without_a_remote_url(self):
        cfg = commands.load_config(_args(monitor_target="metric"))
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(config, "ENROLLMENT_DIR", Path(tmp)):
            config.apply_shared_enrollment(cfg)
            commands._validate(cfg)
        self.assertEqual(cfg.local_targets, ["metric"])
        self.assertEqual(cfg.export_dir("metric"), cfg.job_dir / "metric")

    def test_local_metric_rejects_remote_credentials_and_conflicting_destinations(self):
        for key in ("token_file", "ca_file"):
            with self.subTest(key=key), self.assertRaisesRegex(ConfigError, "--remote-write-url"):
                self._validate(monitor_target="metric", **{key: "/secret"})
        with self.assertRaisesRegex(ConfigError, "--metric-dir"):
            self._validate(monitor_target="metric", metric_dir="/metrics", remote_write_url="https://c/w")

    def test_validate_should_allow_metric_when_center_given(self):
        with tempfile.TemporaryDirectory() as tmp:
            token_file, ca_file = self._credential_files(tmp)
            self._validate(
                monitor_target="metric",
                remote_write_url="https://center/api/write",
                token_file=token_file,
                ca_file=ca_file,
            )

    def test_metric_accepts_dedicated_center_without_credentials(self):
        for url in (
            "http://center:8443",
            "http://center:8443/",
            "http://center:8443/insert/10/prometheus/api/v1/write",
        ):
            cfg = commands.load_config(_args(monitor_target="metric", remote_write_url=url))
            commands._validate(cfg)
            self.assertEqual(cfg.remote_write_url, "http://center:8443/insert/10/prometheus/api/v1/write")

    def test_validate_should_allow_metric_with_system_trust(self):
        with tempfile.TemporaryDirectory() as tmp:
            token_file, _ = self._credential_files(tmp)
            self._validate(monitor_target="metric", remote_write_url="https://center/api/write", token_file=token_file)

    def test_validate_should_reject_missing_token_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(ConfigError, "--token-file must point to a readable file"):
                self._validate(
                    monitor_target="metric",
                    remote_write_url="https://center/api/write",
                    token_file=str(Path(tmp) / "absent.token"),
                )

    def test_validate_should_reject_directory_as_token_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(ConfigError, "--token-file must point to a readable file"):
                self._validate(
                    monitor_target="metric",
                    remote_write_url="https://center/api/write",
                    token_file=tmp,
                )

    def test_validate_should_reject_empty_token_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            token_file = Path(tmp) / "empty.token"
            token_file.write_text("", encoding="utf-8")
            with self.assertRaisesRegex(ConfigError, "--token-file must not point to an empty file"):
                self._validate(
                    monitor_target="metric",
                    remote_write_url="https://center/api/write",
                    token_file=str(token_file),
                )

    def test_validate_should_reject_missing_ca_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            token_file, _ = self._credential_files(tmp)
            with self.assertRaisesRegex(ConfigError, "--ca-file must point to a readable file"):
                self._validate(
                    monitor_target="metric",
                    remote_write_url="https://center/api/write",
                    token_file=token_file,
                    ca_file=str(Path(tmp) / "absent.pem"),
                )

    def test_trace_accepts_original_job_id(self):
        cfg = commands.load_config(_args(monitor_target="trace", job_id="team/train"))
        commands._validate(cfg)
        self.assertEqual(cfg.job_id, "team/train")

    def test_validate_should_preserve_trace_steps_per_file_values(self):
        self.assertEqual(MonitorConfig().trace_steps_per_file, 10)
        for steps in (0, 1, 5, 10):
            with self.subTest(steps=steps):
                self._validate(trace_steps_per_file=steps)
        with self.assertRaises(ConfigError):
            self._validate(trace_steps_per_file=-1)

    def test_validate_should_reject_unsafe_metric_url(self):
        for url in ("http://center/api/write", "https://token@center/api/write", "https://center:0/api/write"):
            with self.subTest(url=url), self.assertRaises(ConfigError):
                self._validate(monitor_target="metric", remote_write_url=url, token_file="/t")


class ParserTest(unittest.TestCase):
    """子命令拆分后每个入口必须绑定到正确的 handler。"""

    def test_handler_should_match_subcommand_when_parsed(self):
        parser = main.build_parser()
        self.assertIs(
            parser.parse_args(["start", "--output-dir", tempfile.gettempdir(), "--job-id", "job-42"]).handler,
            commands.cmd_start,
        )
        self.assertIs(parser.parse_args(["stop"]).handler, commands.cmd_stop)
        self.assertIs(parser.parse_args(["collect", "start"]).handler, commands.cmd_collect_start)
        self.assertIs(parser.parse_args(["collect", "stop"]).handler, commands.cmd_collect_stop)

    def test_removed_token_option_cannot_abbreviate_token_file(self):
        for parser, prefix in ((main.build_parser(), ["start"]), (processor._build_parser(), [])):
            argv = [*prefix, "--output-dir", "/data", "--job-id", "job"]
            self.assertEqual(parser.parse_args([*argv, "--token-file", "/t"]).token_file, "/t")
            for option in (["--token", "value"], ["--token=value"]):
                with self.subTest(prefix=prefix, option=option), mock.patch("sys.stderr", new=io.StringIO()):
                    with self.assertRaises(SystemExit) as error:
                        parser.parse_args([*argv, *option])
                    self.assertEqual(error.exception.code, 2)

    def test_legacy_token_value_is_not_printed(self):
        for option in (["--token", "old-secret"], ["--token=old-secret"]):
            with mock.patch("sys.stderr", new=io.StringIO()) as err, self.assertRaises(SystemExit):
                main.main(["start", "--output-dir", "/data", "--job-id", "job", *option])
            self.assertIn("--token-file", err.getvalue())
            self.assertNotIn("old-secret", err.getvalue())

    def test_output_dir_should_be_required_when_start(self):
        # argparse 的报错信息走 stderr，这里屏蔽掉避免污染测试输出
        with mock.patch("sys.stderr", new=io.StringIO()):
            with self.assertRaises(SystemExit):
                main.build_parser().parse_args(["start", "--job-id", "job-42"])

    def test_start_requires_nonempty_job_id(self):
        parser = main.build_parser()
        for args in ([], ["--job-id", ""], ["--job-id", "  "]):
            with self.subTest(args=args), mock.patch("sys.stderr", new=io.StringIO()), self.assertRaises(SystemExit):
                parser.parse_args(["start", "--output-dir", tempfile.gettempdir(), *args])

    def test_version_should_print_banner_and_exit_when_requested(self):
        # -V 不需要子命令，打印 MindStudio 横幅与构建信息后以 0 退出
        for flag in ("-V", "--version"):
            with self.subTest(flag=flag):
                stream = io.StringIO()
                with mock.patch("sys.stdout", new=stream):
                    with self.assertRaises(SystemExit) as raised:
                        main.build_parser().parse_args([flag])
                self.assertEqual(raised.exception.code, 0)
                output = stream.getvalue()
                self.assertIn("MindStudio", output)
                self.assertIn("Build Info:", output)

    def test_version_text_should_contain_license_and_repository_info(self):
        with tempfile.TemporaryDirectory() as tmp:
            info_path = Path(tmp) / "version.info"
            info_path.write_text(
                "[PACKAGE]\n"
                "Version = 27.0.0\n"
                "Commit = abc1234\n"
                "Date = 2026-12-03T00:00:00Z\n"
                "Repo = https://gitcode.com/Ascend/msmonitor\n",
                encoding="utf-8",
            )
            with mock.patch.object(version, "VERSION_INFO_PATH", info_path):
                text = version.build_version_text()
        self.assertIn("License: Mulan PSL v2.", text)
        self.assertIn("Repo : https://gitcode.com/Ascend/msmonitor", text)
        self.assertIn("msmonitor 27.0.0 (abc1234)", text)

    def test_version_text_should_fall_back_to_installed_metadata_when_missing(self):
        missing = Path(tempfile.gettempdir()) / "missing-msmonitor-version.info"
        with (
            mock.patch.object(version, "VERSION_INFO_PATH", missing),
            mock.patch.object(version, "_installed_version", return_value="9.9.9"),
        ):
            text = version.build_version_text()
        self.assertIn("msmonitor 9.9.9 (unknown)", text)

    def test_generated_version_info_should_round_trip_when_built(self):
        # 覆盖真实链路：构建期写入 version.info，运行时读取
        with tempfile.TemporaryDirectory() as tmp:
            info_path = version.write_version_info(tmp, "27.0.0", commit="abc1234")
            with mock.patch.object(version, "VERSION_INFO_PATH", info_path):
                text = version.build_version_text()
        self.assertIn("msmonitor 27.0.0 (abc1234)", text)
        self.assertIn("Repo : https://gitcode.com/Ascend/msmonitor", text)
        self.assertIn("Build Info:", text)

    def test_version_text_should_fall_back_when_file_is_not_utf8(self):
        with tempfile.TemporaryDirectory() as tmp:
            info_path = Path(tmp) / "version.info"
            info_path.write_bytes(b"[PACKAGE]\nVersion = \xff\xfe\n")
            with (
                mock.patch.object(version, "VERSION_INFO_PATH", info_path),
                mock.patch.object(version, "_installed_version", return_value="9.9.9"),
            ):
                text = version.build_version_text()
        self.assertIn("msmonitor 9.9.9 (unknown)", text)

    def test_version_text_should_tolerate_percent_sign_when_built(self):
        with tempfile.TemporaryDirectory() as tmp:
            info_path = Path(tmp) / "version.info"
            info_path.write_text("[PACKAGE]\nVersion = 27.0.0\nCommit = 100%build\n", encoding="utf-8")
            with mock.patch.object(version, "VERSION_INFO_PATH", info_path):
                text = version.build_version_text()
        self.assertIn("msmonitor 27.0.0 (100%build)", text)

    def test_version_text_should_fall_back_when_version_field_is_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            info_path = Path(tmp) / "version.info"
            info_path.write_text("[PACKAGE]\nCommit = abc1234\n", encoding="utf-8")
            with (
                mock.patch.object(version, "VERSION_INFO_PATH", info_path),
                mock.patch.object(version, "_installed_version", return_value="9.9.9"),
            ):
                text = version.build_version_text()
        self.assertIn("msmonitor 9.9.9 (abc1234)", text)

    def test_job_directory_is_one_component(self):
        for job, name in (
            ("train.8b-1", "train.8b-1"),
            (".", "%2E"),
            ("..", "%2E%2E"),
            ("../team/job", "..%2Fteam%2Fjob"),
            ("team%2Fjob", "team%252Fjob"),
            ("team\\job", "team%5Cjob"),
            ("a=b\n", "a%3Db%0A"),
        ):
            with self.subTest(job=job):
                self.assertEqual(MonitorConfig(job_id=job).job_dir, Path(name))
        longest = "a" * 255
        self.assertEqual(MonitorConfig(job_id=longest).job_dir.name, longest)
        short = MonitorConfig(job_id=longest + "/1").job_dir.name
        self.assertLessEqual(len(short), 255)
        self.assertNotEqual(short, MonitorConfig(job_id=longest + "/2").job_dir.name)
        self.assertNotEqual(short, MonitorConfig(job_id=short).job_dir.name)

    def test_jobs_sharing_output_root_use_separate_directories(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(commands, "DEFAULT_STATE_DIR", str(Path(tmp) / "state")),
            mock.patch.object(commands, "_running_pid", return_value=None) as running,
            mock.patch.object(commands, "_ensure_collector", return_value=(123, None)),
            mock.patch.object(commands, "_ensure_processor", return_value=(456, None)) as launch,
            mock.patch.object(commands, "_socket_path", return_value=Path("/collector.sock")),
            mock.patch.object(commands, "_send_ctrl", return_value=(True, "")) as send,
            mock.patch.object(commands.render, "print_result"),
            mock.patch.dict(os.environ, {"MSMONITOR_LOG_PATH": ""}),
        ):
            root = Path(tmp).resolve() / "output"
            root.mkdir()
            filename = "msmonitor_1234_20261214100000000_0.jsonl"
            (root / filename).touch()
            for job in ("job-A", "job-B"):
                running.return_value = None
                self.assertEqual(commands.cmd_start(_args(job_id=job, output_dir=str(root))), commands.EXIT_OK)
                cfg = launch.call_args.args[0]
                args = processor._build_parser().parse_args(commands._processor_argv(cfg)[3:])
                doc = processor._config(args)
                folder = root / job
                self.assertEqual(Path(doc["input_dir"]), folder / "jsonl")
                self.assertEqual(Path(doc["trace_dir"]), folder / "trace")
                self.assertEqual(commands._log_dir(cfg), folder / "log")
                self.assertEqual(list(Path(doc["input_dir"]).iterdir()), [])
                running.return_value = 123
                self.assertEqual(commands.cmd_collect_start(_args(job_id=None)), commands.EXIT_OK)
                payload = send.call_args.args[1]
                for key in ("reply", "stop_reply"):
                    self.assertEqual(_dyno_parse(payload[key])["NPU_MONITOR_LOG_FILE"], doc["input_dir"])
                (Path(doc["input_dir"]) / filename).touch()
            self.assertTrue((root / "job-A" / "jsonl" / filename).is_file())

    def test_start_rejects_a_file_in_place_of_the_export_job_directory(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(commands, "DEFAULT_STATE_DIR", str(Path(tmp) / "state")),
            mock.patch.object(commands, "_running_pid", return_value=None),
            mock.patch.object(commands, "_ensure_collector") as launch,
        ):
            export = Path(tmp) / "export"
            export.mkdir()
            (export / "job-1").touch()
            for target in ("metric", "trace"):
                args = _args(output_dir=tmp, monitor_target=target, **{f"{target}_dir": str(export)})
                with self.subTest(target=target), self.assertRaisesRegex(ConfigError, "export directory"):
                    commands.cmd_start(args)
            launch.assert_not_called()

    def test_started_config_should_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = commands.load_config(
                _args(
                    output_dir=tmp,
                    job_id="job-1",
                    monitor_target="metric",
                    remote_write_url="https://c/w",
                    token_file="/t",
                    ca_file="/ca",
                )
            )
            cfg.state_dir = tmp
            commands._write_started_config(cfg)
            saved = commands._read_started_config(cfg)
        self.assertEqual(saved["output_dir"], os.path.abspath(tmp))
        self.assertEqual(saved["job_id"], "job-1")
        self.assertEqual(saved["monitor_target"], "metric")
        self.assertNotIn("control_token_file", saved)
        self.assertNotIn("token", saved)

    def test_start_should_only_report_when_running(self):
        # start 只执行一次，重复执行只提示一行，不拉起或补齐任何进程
        started = {"output_dir": str(Path(tempfile.gettempdir()).resolve())}
        out = io.StringIO()
        with (
            mock.patch.object(commands, "_running_pid", return_value=4321),
            mock.patch.object(commands, "_read_started_config", return_value=started),
            mock.patch.object(commands, "_ensure_collector") as ensure_collector,
            mock.patch.object(commands, "_ensure_processor") as ensure_processor,
            mock.patch.object(commands, "_follow") as follow,
            mock.patch.object(commands.render, "print_result") as print_result,
            mock.patch("sys.stdout", new=out),
        ):
            code = commands.cmd_start(_args(output_dir=tempfile.gettempdir()))
        self.assertEqual(code, commands.EXIT_OK)
        ensure_collector.assert_not_called()
        ensure_processor.assert_not_called()
        follow.assert_not_called()
        print_result.assert_not_called()
        self.assertEqual(out.getvalue(), "msmonitor is already running\n")

    def test_config_error_should_render_failure_table(self):
        stream = io.StringIO()
        with (
            mock.patch("sys.stderr", new=stream),
            mock.patch.object(commands, "_running_pid", return_value=None),
        ):
            code = main.main(
                [
                    "start",
                    "--output-dir",
                    tempfile.gettempdir(),
                    "--job-id",
                    "job-42",
                    "--remote-write-url",
                    "ftp://example.com",
                ]
            )
        self.assertEqual(code, commands.EXIT_CONFIG)
        output = stream.getvalue()
        self.assertIn(render.LOGO_LINES[0], output)
        self.assertIn("Error", output)
        self.assertIn("--remote-write-url", output)
        self.assertNotIn("Command", output)
        self.assertNotIn("Status", output)

    def _collect_start_rows(self, ack="ok", expected=commands.EXIT_OK, **kwargs):
        with (
            mock.patch.object(commands, "_running_pid", return_value=123),
            mock.patch.object(commands, "_running_processor_pid", return_value=None),
            mock.patch.object(
                commands, "_read_started_config", return_value={"output_dir": tempfile.gettempdir(), "job_id": "job-1"}
            ),
            mock.patch.object(commands, "_ensure_dir"),
            mock.patch.object(commands, "_ensure_collector", return_value=(123, None)),
            mock.patch.object(commands, "_socket_path", return_value=Path("/collector.sock")),
            mock.patch.object(commands, "_send_ctrl", return_value=(True, ack)),
            mock.patch.object(commands.render, "print_result") as print_result,
        ):
            self.assertEqual(commands.cmd_collect_start(_args(**kwargs)), expected)
        return dict(print_result.call_args.args[0]) if print_result.called else {}

    def test_collect_start_reports_waiting_before_training(self):
        self.assertEqual(self._collect_start_rows(ack="ok waiting")["Note"], "Waiting for training registration")
        self.assertIn("next poll", self._collect_start_rows(ack="ok armed=2")["Note"])

    def test_old_collector_cannot_confirm_early_start(self):
        with mock.patch("sys.stderr", new_callable=io.StringIO) as stderr:
            rows = self._collect_start_rows(ack="ok armed=0", expected=commands.EXIT_ERROR)
        self.assertFalse(rows)
        self.assertIn("Restart msmonitor", stderr.getvalue())

    def test_collect_start_rejects_missing_saved_job_id(self):
        with (
            mock.patch.object(commands, "_running_pid", return_value=123),
            mock.patch.object(commands, "_read_started_config", return_value={"output_dir": tempfile.gettempdir()}),
            self.assertRaises(ConfigError),
        ):
            commands.cmd_collect_start(_args(job_id=None))

    def test_collect_start_should_reject_when_running_without_saved_config(self):
        with (
            mock.patch.object(commands, "_running_pid", return_value=123),
            mock.patch.object(commands, "_read_started_config", return_value=None),
        ):
            with self.assertRaises(commands.ConfigError):
                commands.cmd_collect_start(_args())

    def test_collect_start_should_show_rotate_values_when_specified_or_not(self):
        cases = (
            ({}, "100000", "10"),
            ({"json_rotate_log_files": -1}, "100000", "-1"),
            ({"json_rotate_log_lines": 5000}, "5000", "10"),
            ({"json_rotate_log_lines": 5000, "json_rotate_log_files": 3}, "5000", "3"),
        )
        for kwargs, lines, files in cases:
            with self.subTest(**kwargs):
                rows = self._collect_start_rows(**kwargs)
                self.assertEqual(rows["Jsonl Rotate Lines"], lines)
                self.assertEqual(rows["Jsonl Rotate Files"], files)
                self.assertEqual(rows["Output Dir"], tempfile.gettempdir())

    def test_monitor_target_should_be_parsed_when_start(self):
        args = main.build_parser().parse_args(
            [
                "start",
                "--output-dir",
                tempfile.gettempdir(),
                "--job-id",
                "job-42",
                "--monitor-target",
                "metric",
            ]
        )
        self.assertEqual(args.monitor_target, "metric")

    def test_monitor_target_should_default_to_trace_and_metric_when_absent(self):
        self.assertEqual(MonitorConfig().monitor_target, ["trace", "metric"])


class LogDirTest(unittest.TestCase):
    """日志目录默认落在产物目录下，可被 MSMONITOR_LOG_PATH 覆盖。"""

    def test_log_dir_should_default_to_job_dir_when_unset(self):
        cfg = MonitorConfig(output_dir=tempfile.gettempdir(), job_id="job-1")
        with mock.patch.dict(os.environ, {"MSMONITOR_LOG_PATH": ""}):
            self.assertEqual(commands._log_dir(cfg), Path(cfg.output_dir) / "job-1" / "log")

    def test_log_dir_should_follow_env_when_set(self):
        cfg = MonitorConfig(output_dir=tempfile.gettempdir(), job_id="job-1")
        target = os.path.join(tempfile.gettempdir(), "msmonitor-log")
        with mock.patch.dict(os.environ, {"MSMONITOR_LOG_PATH": target}):
            self.assertEqual(commands._log_dir(cfg), Path(target))

    def test_spawn_should_pass_log_directory_and_preserve_environment(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.dict(os.environ, {"KEEP_EXISTING": "yes"}, clear=True),
            mock.patch.object(commands.subprocess, "Popen") as popen,
        ):
            log_path = Path(tmp) / "processor.log"
            commands._spawn_detached(["processor"], log_path)
        self.assertEqual(popen.call_args.kwargs["env"], {"MSMONITOR_LOG_PATH": tmp, "KEEP_EXISTING": "yes"})


class ProcessorTest(unittest.TestCase):
    """数据处理子进程：只透传 start 参数，不自行决定产物目录。"""

    def _cfg(self, **kwargs):
        cfg = commands.load_config(_args(output_dir=tempfile.gettempdir(), **kwargs))
        cfg.state_dir = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(cfg.state_dir, ignore_errors=True))
        return cfg

    def test_argv_should_reuse_python_process_when_built(self):
        argv = commands._processor_argv(self._cfg())
        self.assertEqual(argv[:3], [sys.executable, "-m", "msmonitor_cli.processor"])

    def test_start_reads_shared_credentials_using_only_center_address(self):
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            origin = "https://center.example:8443"
            write_url = origin + "/insert/10/prometheus/api/v1/write"
            (directory / "client.json").write_text(
                json.dumps(
                    {"version": 1, "origin": origin, "tenant": "10", "remote_write_url": write_url, "has_ca": False}
                ),
                encoding="utf-8",
            )
            (directory / "write.token").touch()
            cfg = self._cfg(remote_write_url=write_url, monitor_target="metric")
            with mock.patch.object(config, "ENROLLMENT_DIR", directory):
                with self.assertRaisesRegex(ConfigError, "check the mounted files and HTTPS address"):
                    config.apply_shared_enrollment(
                        self._cfg(remote_write_url="https://elsewhere.example", monitor_target="metric")
                    )
                config.apply_shared_enrollment(cfg)
                address_only = self._cfg(remote_write_url=origin, monitor_target="metric")
                config.apply_shared_enrollment(address_only)
                self.assertEqual(address_only.remote_write_url, write_url)
                self.assertEqual(address_only.token_file, cfg.token_file)
                with self.assertRaisesRegex(ConfigError, "check the mounted files and HTTPS address"):
                    config.apply_shared_enrollment(
                        self._cfg(remote_write_url=write_url.replace("/10/", "/20/"), monitor_target="metric")
                    )
                dedicated = self._cfg(
                    remote_write_url=write_url.replace("https://", "http://"), monitor_target="metric"
                )
                with self.assertRaisesRegex(ConfigError, "check the mounted files and HTTPS address"):
                    config.apply_shared_enrollment(dedicated)
            args = processor._build_parser().parse_args(commands._processor_argv(cfg)[3:])
            native = processor._config(args)
            self.assertEqual(native["remote_write_url"], write_url)
            self.assertEqual(native["token_file"], str(directory / "write.token"))
            self.assertEqual(native["ca_file"], "")

    def test_shared_enrollment_does_not_fallback_when_manifest_is_missing(self):
        origin = "https://center.example:8443"
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder) / "enrollment"
            cfg = MonitorConfig(remote_write_url=origin, monitor_target=["metric"])
            with mock.patch.object(config, "ENROLLMENT_DIR", directory):
                config.apply_shared_enrollment(cfg)
                self.assertEqual(cfg.remote_write_url, origin)
                directory.mkdir()
                with self.assertRaisesRegex(ConfigError, "Shared enrollment requires .*client.json"):
                    config.apply_shared_enrollment(cfg)

    def test_shared_enrollment_rejects_non_string_url_fields(self):
        origin = "https://center.example:8443"
        descriptor = {
            "version": 1,
            "origin": origin,
            "tenant": "10",
            "remote_write_url": origin + "/insert/10/prometheus/api/v1/write",
            "has_ca": False,
        }
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(config, "ENROLLMENT_DIR", Path(folder)):
            manifest = Path(folder) / "client.json"
            for field in ("origin", "remote_write_url"):
                for value in (42, True, ["https://center.example"], {"host": "center.example"}, None):
                    with self.subTest(field=field, value=value):
                        manifest.write_text(json.dumps({**descriptor, field: value}), encoding="utf-8")
                        cfg = MonitorConfig(remote_write_url=origin, monitor_target=["metric"])
                        with self.assertRaisesRegex(ConfigError, "check the mounted files and HTTPS address"):
                            config.apply_shared_enrollment(cfg)

    def test_argv_should_pass_start_params_when_built(self):
        cfg = self._cfg(
            job_id="job-9",
            remote_write_url="https://c/w",
            token_file="/t",
            ca_file="/ca",
            monitor_target="metric",
        )
        argv = commands._processor_argv(cfg)
        for expected in (
            "--output-dir",
            "--job-id",
            "job-9",
            "https://c/w",
            "/t",
            "/ca",
            "--monitor-target",
            "metric",
        ):
            self.assertIn(expected, argv)

    def test_argv_should_not_decide_result_dir_when_built(self):
        self.assertNotIn("--result-dir", commands._processor_argv(self._cfg()))

    def test_argv_should_pass_default_monitor_target_when_built(self):
        argv = commands._processor_argv(self._cfg())
        self.assertEqual(argv[argv.index("--monitor-target") + 1], "trace")

    def test_stop_processor_should_return_none_without_pid(self):
        self.assertIsNone(commands._stop_processor(self._cfg()))

    def test_collector_should_receive_output_log_directory(self):
        cfg = self._cfg()
        process = mock.Mock(pid=2468)
        with (
            mock.patch.object(commands, "_running_pid", side_effect=[None, 2468]),
            mock.patch.object(commands, "_purge_runtime_files"),
            mock.patch.object(commands, "_collector_log_path", return_value=Path(cfg.output_dir) / "collector.log"),
            mock.patch.object(commands, "_prune_logs"),
            mock.patch.object(commands, "_spawn_detached", return_value=process) as spawn,
        ):
            pid, log_path = commands._ensure_collector(cfg)
        self.assertEqual(pid, 2468)
        # 拉起方带回实际打开的日志路径，--follow 直接用它，不按文件名挑选
        self.assertEqual(log_path, Path(cfg.output_dir) / "collector.log")
        spawn.assert_called_once_with(
            [sys.executable, "-m", commands.COLLECTOR_MODULE], Path(cfg.output_dir) / "collector.log"
        )

    def test_collector_should_return_no_log_path_when_already_running(self):
        cfg = self._cfg()
        with (
            mock.patch.object(commands, "_running_pid", return_value=2468),
            mock.patch.object(commands, "_spawn_detached") as spawn,
        ):
            self.assertEqual(commands._ensure_collector(cfg), (2468, None))
        spawn.assert_not_called()

    def test_processor_should_receive_output_log_directory(self):
        cfg = self._cfg()
        with tempfile.TemporaryDirectory() as tmp:
            pid_path = Path(tmp) / "processor.pid"
            process = mock.Mock(pid=2469)
            process.poll.return_value = None
            with (
                mock.patch.object(commands, "_running_processor_pid", return_value=None),
                mock.patch.object(commands, "_processor_log_path", return_value=Path(tmp) / "processor.log"),
                mock.patch.object(commands, "_processor_pid_path", return_value=pid_path),
                mock.patch.object(commands, "_prune_logs"),
                mock.patch.object(commands, "_spawn_detached", return_value=process) as spawn,
                mock.patch.object(commands.time, "time", side_effect=[0.0, 1.0]),
                mock.patch.object(commands.time, "sleep"),
            ):
                pid, log_path = commands._ensure_processor(cfg)
            self.assertEqual(pid, 2469)
            self.assertEqual(log_path, Path(tmp) / "processor.log")
            spawn.assert_called_once_with(commands._processor_argv(cfg), Path(tmp) / "processor.log")

    def _failing_processor(self, cfg, tmp):
        """processor 拉起后立刻退出的场景；返回 pid 文件路径与 stderr。"""
        pid_path = Path(tmp) / "processor.pid"
        process = mock.Mock(pid=2469, returncode=1)
        process.poll.return_value = 1
        return pid_path, mock.patch.multiple(
            commands,
            _running_processor_pid=mock.Mock(return_value=None),
            _processor_log_path=mock.Mock(return_value=Path(tmp) / "processor.log"),
            _processor_pid_path=mock.Mock(return_value=pid_path),
            _prune_logs=mock.Mock(),
            _spawn_detached=mock.Mock(return_value=process),
        )

    def test_processor_failure_should_collect_warning_when_list_given(self):
        cfg = self._cfg()
        warnings = []
        with tempfile.TemporaryDirectory() as tmp:
            pid_path, patches = self._failing_processor(cfg, tmp)
            with (
                patches,
                mock.patch.object(commands.time, "time", side_effect=[0.0, 0.1]),
                mock.patch.object(commands.time, "sleep"),
                mock.patch("sys.stderr", new=io.StringIO()) as stderr,
            ):
                pid, _ = commands._ensure_processor(cfg, warnings)
            self.assertIsNone(pid)
            self.assertFalse(pid_path.exists())
        self.assertEqual(len(warnings), 1)
        self.assertIn("data processing process exited after start (code=1)", warnings[0])
        # 传入列表时不再直接打 stderr，由调用方在结果表格之后统一输出
        self.assertEqual(stderr.getvalue(), "")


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

    def test_collect_stop_requests_one_trace_flush_after_collector_ack(self):
        with (
            tempfile.TemporaryDirectory() as state_dir,
            mock.patch.object(commands, "DEFAULT_STATE_DIR", state_dir),
            mock.patch.object(commands, "_running_pid", return_value=123),
            mock.patch.object(commands, "_running_processor_pid", return_value=456),
            mock.patch.object(commands, "_socket_path", return_value="/collector.sock"),
            mock.patch.object(commands, "_send_ctrl", side_effect=[(False, "timeout"), (True, "")]),
            mock.patch.object(commands.render, "print_result"),
            mock.patch.object(processor, "install_stop_signals") as stop_signal,
            mock.patch.object(processor.time, "sleep"),
        ):
            request = Path(state_dir) / config.OUTPUT_FLUSH_FILE
            with self.assertRaises(ConfigError):
                commands.cmd_collect_stop(_args())
            self.assertFalse(request.exists())
            self.assertEqual(commands.cmd_collect_stop(_args()), commands.EXIT_OK)

            ipc = mock.Mock()
            ipc.process_poll_group_request.return_value = False
            stop_signal.return_value.is_set.side_effect = [False, False, True]
            self.assertEqual(self._run_main(ipc, state_dir=state_dir), 0)
            ipc.process_request_output_flush.assert_called_once_with()
            self.assertFalse(request.exists())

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
                commands.load_config(_args(monitor_target=target, remote_write_url=url, metric_step_per_file=3))
        for count in (0, -1):
            cfg = commands.load_config(
                _args(monitor_target="metric", metric_dir="/metrics", metric_step_per_file=count)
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
