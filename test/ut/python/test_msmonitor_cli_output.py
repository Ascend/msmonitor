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

"""msmonitor_cli 输出单测：LOGO + 结果表格、--follow 实时日志与停止路径。

运行：python -m unittest discover -s test/ut/python -p "test_msmonitor_cli_output.py"
"""

import io
import os
import shutil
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
from msmonitor_cli import render  # noqa: E402
from msmonitor_cli import version  # noqa: E402
from msmonitor_cli.config import MonitorConfig  # noqa: E402


def _args(**kwargs):
    base = dict(
        job_id="job-1",
        output_dir=tempfile.gettempdir(),
        monitor_target="trace",
        token_file=None,
    )
    base.update(kwargs)
    return SimpleNamespace(**base)


class StartOutputTest(unittest.TestCase):
    """start 的结果表格、已有实例提示与 --follow 开关。"""

    def _start(self, **kwargs):
        """新拉起：collector 不在运行，_ensure_collector/_ensure_processor 各返回 pid 和日志路径。"""
        with (
            mock.patch.object(commands, "_running_pid", return_value=None),
            mock.patch.object(
                commands, "_ensure_collector", return_value=(4321, Path("/log/collector.log"))
            ) as ensure_collector,
            mock.patch.object(
                commands, "_ensure_processor", return_value=(4322, Path("/log/processor.log"))
            ) as ensure_processor,
            mock.patch.object(commands, "_write_started_config"),
            mock.patch.object(commands, "_ensure_dir"),
            mock.patch.object(commands, "apply_shared_enrollment"),
            mock.patch.object(commands, "validate_collector"),
            mock.patch.object(commands, "_follow", return_value=commands.EXIT_OK) as follow,
            mock.patch.object(commands.render, "print_result") as print_result,
        ):
            code = commands.cmd_start(_args(**kwargs))
        return code, follow, print_result, ensure_collector, ensure_processor

    def _start_when_running(self, **kwargs):
        out = io.StringIO()
        with (
            mock.patch.object(commands, "_running_pid", return_value=4321),
            mock.patch.object(
                commands, "_read_started_config", return_value={"output_dir": os.path.realpath(tempfile.gettempdir())}
            ),
            mock.patch.object(commands, "_ensure_collector") as ensure_collector,
            mock.patch.object(commands, "_ensure_processor") as ensure_processor,
            mock.patch.object(commands, "_follow", return_value=commands.EXIT_OK) as follow,
            mock.patch.object(commands.render, "print_result") as print_result,
            mock.patch("sys.stdout", new=out),
        ):
            code = commands.cmd_start(_args(**kwargs))
        return code, out.getvalue(), follow, print_result, ensure_collector, ensure_processor

    def test_start_should_follow_logs_when_requested(self):
        # --follow：拉起后转入前台跟随，日志路径用拉起时实际打开的那两个
        code, follow, _, _, _ = self._start(follow=True)
        self.assertEqual(code, commands.EXIT_OK)
        follow.assert_called_once()
        self.assertEqual(follow.call_args.args[0].output_dir, os.path.realpath(tempfile.gettempdir()))
        self.assertEqual(follow.call_args.args[1:], (Path("/log/collector.log"), Path("/log/processor.log")))

    def test_start_should_return_without_following_by_default(self):
        code, follow, _, _, _ = self._start()
        self.assertEqual(code, commands.EXIT_OK)
        follow.assert_not_called()

    def test_start_table_should_drop_command_status_state_dir_and_next_step(self):
        _, _, print_result, _, _ = self._start()
        rows = dict(print_result.call_args.args[0])
        for dropped in ("Command", "Status", "State Dir", "Next Step"):
            self.assertNotIn(dropped, rows)
        for kept in ("Job Id", "Output Dir", "Log", "Monitor Target", "Collector Pid", "Processor Pid"):
            self.assertIn(kept, rows)
        # 日志只给目录，不给具体文件
        self.assertNotIn("Collector Log", rows)
        self.assertNotIn("Processor Log", rows)
        self.assertEqual(rows["Log"], os.path.join(os.path.realpath(tempfile.gettempdir()), "job-1", "log"))
        # 字段名统一为首字母大写，不再混用全大写缩写
        self.assertNotIn("PID", rows)
        self.assertNotIn("ID", rows)
        self.assertNotIn("URL", rows)
        self.assertNotIn("CA File", rows)

    def test_start_should_print_one_line_when_already_running(self):
        # 已有实例：只提示一行，不拉起任何进程，不输出表格；带不带 --follow 都一样
        for follow in (False, True):
            with self.subTest(follow=follow):
                code, output, follow_mock, print_result, ensure_collector, ensure_processor = self._start_when_running(
                    follow=follow
                )
                self.assertEqual(code, commands.EXIT_OK)
                self.assertEqual(output, "msmonitor is already running\n")
                print_result.assert_not_called()
                ensure_collector.assert_not_called()
                ensure_processor.assert_not_called()
                follow_mock.assert_not_called()

    def test_start_displays_actual_job_paths_only_for_enabled_local_targets(self):
        _, _, result, _, _ = self._start(monitor_target=None)
        rows = dict(result.call_args.args[0])
        job = Path(os.path.realpath(tempfile.gettempdir())) / "job-1"
        self.assertEqual(rows["Metric Dir"], str(job / "metric"))
        self.assertEqual(rows["Trace Dir"], str(job / "trace"))
        self.assertNotIn("Center Url", rows)
        _, _, result, _, _ = self._start(monitor_target="trace")
        self.assertNotIn("Metric Dir", dict(result.call_args.args[0]))

    def test_start_should_only_show_token_file(self):
        for token_file in ("/run/secrets/token", None):
            with self.subTest(token_file=token_file):
                _, _, print_result, _, _ = self._start(
                    monitor_target="metric", remote_write_url="https://c/w", token_file=token_file
                )
                rows = dict(print_result.call_args.args[0])
                self.assertEqual(rows["Token File"], token_file or "-")
                self.assertNotIn("Token", rows)
                self.assertNotIn("Metric Dir", rows)

    def test_start_should_report_processor_failure_after_the_table_when_processor_exits(self):
        out, err = io.StringIO(), io.StringIO()
        order = []

        def _processor_fails(_cfg, warnings):
            warnings.append("warning: data processing process exited after start (code=1), see log: /tmp/x")
            return None, Path("/tmp/x")

        def _table(*_args, **_kwargs):
            order.append(("table", err.getvalue()))

        with (
            mock.patch.object(commands, "_running_pid", return_value=None),
            mock.patch.object(commands, "_ensure_collector", return_value=(4321, Path("/log/collector.log"))),
            mock.patch.object(commands, "_ensure_processor", side_effect=_processor_fails),
            mock.patch.object(commands, "_write_started_config"),
            mock.patch.object(commands, "_ensure_dir"),
            mock.patch.object(commands, "apply_shared_enrollment"),
            mock.patch.object(commands, "validate_collector"),
            mock.patch.object(commands.render, "print_result", side_effect=_table) as print_result,
            mock.patch("sys.stdout", new=out),
            mock.patch("sys.stderr", new=err),
        ):
            code = commands.cmd_start(_args())
            order.append(("warning", err.getvalue()))
        rows = dict(print_result.call_args.args[0])
        self.assertEqual(code, commands.EXIT_OK)
        self.assertEqual(rows["Processor Pid"], "not running")
        # 告警在表格之后才打到 stderr
        self.assertEqual(order[0], ("table", ""))
        self.assertIn("exited after start", order[1][1])

    def test_follow_should_default_to_off_and_be_set_by_flag(self):
        parser = main.build_parser()
        base = ["start", "--output-dir", tempfile.gettempdir(), "--job-id", "job-42"]
        self.assertFalse(parser.parse_args(base).follow)
        for flag in ("-f", "--follow"):
            with self.subTest(flag=flag):
                self.assertTrue(parser.parse_args(base + [flag]).follow)


class StopOutputTest(unittest.TestCase):
    """stop / collect stop 的结果表格：都带 Output Dir；stop / collect stop / collect start 未运行时只打印一行。"""

    @staticmethod
    def _rows(print_result):
        return dict(print_result.call_args.args[0]) if print_result.called else {}

    def test_stop_should_show_output_dir_and_stopped_pids(self):
        out = io.StringIO()
        with (
            mock.patch.object(commands, "_stop_all", return_value=(11, 22, True)),
            mock.patch.object(commands, "_read_started_config", return_value={"output_dir": "/data/out"}),
            mock.patch.object(commands.render, "print_result") as print_result,
            mock.patch("sys.stdout", new=out),
        ):
            code = commands.cmd_stop(_args())
        rows = self._rows(print_result)
        self.assertEqual(code, commands.EXIT_OK)
        self.assertEqual(rows["Output Dir"], "/data/out")
        self.assertEqual(rows["Processor Pid"], "stopped (11)")
        self.assertEqual(rows["Collector Pid"], "stopped (22)")
        self.assertNotIn("Status", rows)

    def test_stop_should_show_stop_config_row_when_not_delivered(self):
        with (
            mock.patch.object(commands, "_stop_all", return_value=(11, 22, False)),
            mock.patch.object(commands, "_read_started_config", return_value={"output_dir": "/data/out"}),
            mock.patch.object(commands.render, "print_result") as print_result,
            mock.patch("sys.stdout", new=io.StringIO()),
        ):
            code = commands.cmd_stop(_args())
        rows = self._rows(print_result)
        self.assertEqual(code, commands.EXIT_OK)
        self.assertEqual(rows["Collector Pid"], "stopped (22)")
        self.assertIn("not delivered", rows["Stop Config"])

    def test_stop_should_print_one_line_when_not_running(self):
        out = io.StringIO()
        with (
            mock.patch.object(commands, "_stop_all", return_value=(None, None, True)),
            mock.patch.object(commands, "_read_started_config", return_value=None),
            mock.patch.object(commands.render, "print_result") as print_result,
            mock.patch("sys.stdout", new=out),
        ):
            code = commands.cmd_stop(_args())
        self.assertEqual(code, commands.EXIT_OK)
        print_result.assert_not_called()
        self.assertEqual(out.getvalue().strip(), "msmonitor is not running")

    def test_collect_start_should_print_one_line_when_not_running(self):
        out = io.StringIO()
        with (
            mock.patch.object(commands, "_running_pid", return_value=None),
            mock.patch.object(commands, "_running_processor_pid", return_value=None),
            mock.patch.object(commands, "_read_started_config") as read_config,
            mock.patch.object(commands, "_send_ctrl") as send,
            mock.patch.object(commands.render, "print_result") as print_result,
            mock.patch("sys.stdout", new=out),
        ):
            code = commands.cmd_collect_start(_args())
        self.assertEqual(code, commands.EXIT_OK)
        self.assertEqual(out.getvalue().strip(), "msmonitor is not running")
        print_result.assert_not_called()
        read_config.assert_not_called()
        send.assert_not_called()

    def _collect_stop(self, running):
        state_dir = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(state_dir, ignore_errors=True))
        out = io.StringIO()
        with (
            mock.patch.object(commands, "DEFAULT_STATE_DIR", state_dir),
            mock.patch.object(commands, "_running_pid", return_value=running),
            mock.patch.object(commands, "_read_started_config", return_value={"output_dir": "/data/out"}),
            mock.patch.object(commands, "_socket_path", return_value=Path("/collector.sock")),
            mock.patch.object(commands, "_send_ctrl", return_value=(True, "")),
            mock.patch.object(commands, "_running_processor_pid", return_value=None),
            mock.patch.object(commands.render, "print_result") as print_result,
            mock.patch("sys.stdout", new=out),
        ):
            code = commands.cmd_collect_stop(_args())
        return code, self._rows(print_result), out.getvalue(), print_result

    def test_collect_stop_should_only_show_output_dir_and_note(self):
        code, rows, _, _ = self._collect_stop(running=22)
        self.assertEqual(code, commands.EXIT_OK)
        self.assertEqual(list(rows), ["Output Dir", "Note"])
        self.assertEqual(rows["Output Dir"], "/data/out")

    def test_collect_stop_should_print_one_line_when_not_running(self):
        code, rows, output, print_result = self._collect_stop(running=None)
        self.assertEqual(code, commands.EXIT_OK)
        self.assertEqual(rows, {})
        print_result.assert_not_called()
        self.assertEqual(output.strip(), "msmonitor is not running")


class RenderTest(unittest.TestCase):
    """LOGO 与结果表格：等宽对齐、长值折行不截断、ASCII 兜底。"""

    def test_logo_should_be_rectangular_when_rendered(self):
        self.assertEqual(len(render.LOGO_LINES), 5)
        self.assertEqual({render.display_width(line) for line in render.LOGO_LINES}, {66})

    def test_banner_should_contain_logo_only(self):
        banner = render.build_banner()
        self.assertEqual(banner.splitlines(), [*render.LOGO_LINES, ""])
        self.assertNotIn("MindStudio", banner)

    def test_version_should_stay_in_version_text_only(self):
        info = {"version": "27.0.0", "commit": "abc1234", "date": "unknown", "repo": "repo"}
        with mock.patch.object(version, "_load_version_info", return_value=info):
            banner = render.build_banner()
            # -V 仍然给出完整构建信息
            self.assertIn("msmonitor 27.0.0 (abc1234)", version.build_version_text())
        self.assertNotIn("27.0.0", banner)
        self.assertNotIn("abc1234", banner)

    def test_table_should_align_columns_and_keep_every_value(self):
        rows = [("Status", "started"), ("Collector Log", "/data/" + "x" * 90)]
        table = render.format_table(rows, total_width=60)
        lines = table.splitlines()
        self.assertEqual(len({render.display_width(line) for line in lines}), 1)
        self.assertLessEqual(render.display_width(lines[0]), 60)
        self.assertIn("│ Status", lines[1])
        # 没有表头行：首行就是边框，第二行就是第一条记录
        self.assertNotIn("Field", table)
        self.assertNotIn("Value", table)
        # 长路径折成多行，拼接回去必须与原值一致
        value = "".join(line.split("│")[2].strip() for line in lines[2:-1])
        self.assertEqual(value, rows[1][1])

    def test_table_should_fall_back_to_ascii_when_unicode_disabled(self):
        table = render.format_table([("Status", "failed"), ("Error", "bad")], unicode=False, total_width=80)
        self.assertTrue(all(ord(char) < 128 for char in table))
        self.assertIn("| Status", table)

    def test_long_path_should_break_at_separator_instead_of_mid_name(self):
        path = "/tmp/msmonitor/out/log/" + "msmonitor_collector.host.user.log.20261209-113246"
        lines = render.wrap_value(path, 50)
        self.assertEqual(lines[0], "/tmp/msmonitor/out/log/")
        self.assertEqual("".join(lines), path)
        self.assertTrue(all(render.display_width(line) <= 50 for line in lines))

    def test_wide_characters_should_count_as_two_columns(self):
        self.assertEqual(render.display_width("作业ab"), 6)
        table = render.format_table([("名称", "作业名称"), ("Status", "ok")], total_width=40)
        self.assertEqual(len({render.display_width(line) for line in table.splitlines()}), 1)

    def test_log_line_should_carry_source_prefix(self):
        self.assertEqual(render.format_log_line("collector", "hello"), "[collector] hello\n")
        self.assertEqual(render.format_log_line("processor", ""), "[processor]\n")

    def test_print_result_should_write_banner_and_table(self):
        class Utf8Stream(io.StringIO):
            encoding = "utf-8"

        stream = Utf8Stream()
        render.print_result([("Output Dir", "/data/out"), ("Note", "hello")], stream=stream)
        output = stream.getvalue()
        self.assertEqual(output.splitlines()[:5], list(render.LOGO_LINES))
        self.assertLess(output.index("┌"), output.index("Output Dir"))
        self.assertIn("/data/out", output)
        self.assertIn("hello", output)
        # 非交互输出不带颜色控制符
        self.assertNotIn("\033[", output)

    def test_output_should_escape_characters_the_stream_cannot_encode(self):
        # 非 UTF-8 终端/管道下，路径或日志里的中文不应让命令带着 traceback 中途退出
        raw = io.BytesIO()
        stream = io.TextIOWrapper(raw, encoding="ascii")
        with mock.patch("sys.stdout", new=stream), mock.patch("sys.stderr", new=stream):
            render.harden_output(stream, stream)
            render.print_result([("Output Dir", "/data/中文")])
            stream.flush()
        self.assertIn(b"\\u4e2d\\u6587", raw.getvalue())


class FollowTest(unittest.TestCase):
    """--follow：实时输出两个子进程日志，Ctrl+C 停止，外部 stop 也结束跟随。"""

    @staticmethod
    def _append(path: Path, text: str) -> None:
        with path.open("a", encoding="utf-8") as handle:
            handle.write(text)

    def test_tail_should_wait_for_file_and_hold_partial_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "processor.log"
            tail = commands._LogTail("processor", path)
            try:
                self.assertEqual(tail.read_lines(), [])
                path.write_text("first\nsecond", encoding="utf-8")
                self.assertEqual(tail.read_lines(), ["first"])
                self.assertEqual(tail.read_lines(), [])
                self.assertEqual(tail.read_lines(final=True), ["second"])
            finally:
                tail.close()

    def test_tail_should_reread_from_start_when_file_is_truncated(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "collector.log"
            path.write_text("old1\nold2\n", encoding="utf-8")
            tail = commands._LogTail("collector", path)
            try:
                self.assertEqual(tail.read_lines(), ["old1", "old2"])
                path.write_text("new\n", encoding="utf-8")
                self.assertEqual(tail.read_lines(), ["new"])
            finally:
                tail.close()

    @unittest.skipUnless(os.name == "posix", "requires renaming an open file")
    def test_tail_should_reopen_when_file_is_replaced(self):
        # rotate/rename 后重建：旧句柄读不到新内容，必须重开
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "collector.log"
            path.write_text("old\n", encoding="utf-8")
            tail = commands._LogTail("collector", path)
            try:
                self.assertEqual(tail.read_lines(), ["old"])
                path.rename(Path(tmp) / "collector.log.1")
                path.write_text("new\n", encoding="utf-8")
                self.assertEqual(tail.read_lines(), ["new"])
            finally:
                tail.close()

    def test_stream_should_prefix_lines_and_drain_after_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            collector_log = Path(tmp) / "collector.log"
            processor_log = Path(tmp) / "processor.log"
            collector_log.write_text("c1\n", encoding="utf-8")
            tails = [commands._LogTail("collector", collector_log), commands._LogTail("processor", processor_log)]
            alive = iter([True, False])

            def _sleep(_seconds):
                self._append(collector_log, "c2\n")
                self._append(processor_log, "p1\npartial")

            out = io.StringIO()
            try:
                with mock.patch.object(commands.time, "sleep", side_effect=_sleep):
                    commands._stream_logs(tails, lambda: next(alive), out, poll_interval_s=0)
            finally:
                for tail in tails:
                    tail.close()
        self.assertEqual(
            out.getvalue().splitlines(),
            ["[collector] c1", "[collector] c2", "[processor] p1", "[processor] partial"],
        )

    def _follow(self, stream_logs, stop_all_result=(11, 22, True), processor_log=None):
        cfg = MonitorConfig(state_dir=tempfile.gettempdir(), output_dir=tempfile.gettempdir())
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(commands, "_stream_logs", side_effect=stream_logs) as stream,
            mock.patch.object(commands, "_stop_all", return_value=stop_all_result) as stop_all,
            mock.patch.object(commands.render, "print_result") as print_result,
            mock.patch("sys.stdout", new=out),
            mock.patch("sys.stderr", new=err),
        ):
            code = commands._follow(cfg, Path(tempfile.gettempdir()) / "collector.log", processor_log)
        return code, out.getvalue(), err.getvalue(), stop_all, print_result, stream

    def test_follow_should_tail_only_the_given_log_paths(self):
        # 跟随的是拉起时实际打开的日志文件，不按文件名挑选；processor 没起来就不跟
        with tempfile.TemporaryDirectory() as tmp:
            processor_log = Path(tmp) / "processor.log"
            _, _, _, _, _, stream = self._follow(None)
            self.assertEqual(
                [(tail.name, tail.path) for tail in stream.call_args.args[0]],
                [("collector", Path(tempfile.gettempdir()) / "collector.log")],
            )
            processor_log.write_text("", encoding="utf-8")
            _, _, _, _, _, stream = self._follow(None, processor_log=processor_log)
            self.assertEqual(
                [(tail.name, tail.path) for tail in stream.call_args.args[0]],
                [("collector", Path(tempfile.gettempdir()) / "collector.log"), ("processor", processor_log)],
            )

    def test_follow_should_stop_both_processes_on_ctrl_c_without_table(self):
        code, output, errors, stop_all, print_result, _ = self._follow(KeyboardInterrupt)
        self.assertEqual(code, commands.EXIT_OK)
        stop_all.assert_called_once()
        self.assertIn("stopping msmonitor", output)
        self.assertNotIn("│", output)
        self.assertEqual(errors, "")
        print_result.assert_not_called()

    def test_follow_should_end_without_stopping_when_processes_are_gone(self):
        code, output, _, stop_all, print_result, _ = self._follow(None)
        self.assertEqual(code, commands.EXIT_OK)
        stop_all.assert_not_called()
        print_result.assert_not_called()
        self.assertIn("follow ended", output)

    def test_follow_should_warn_when_stop_config_is_not_delivered(self):
        code, _, errors, _, print_result, _ = self._follow(KeyboardInterrupt, stop_all_result=(None, 22, False))
        self.assertEqual(code, commands.EXIT_OK)
        self.assertIn("not delivered", errors)
        print_result.assert_not_called()

    def test_follow_should_keep_processes_when_pipe_is_closed(self):
        cfg = MonitorConfig(state_dir=tempfile.gettempdir(), output_dir=tempfile.gettempdir())
        with (
            mock.patch.object(commands, "_stream_logs", side_effect=BrokenPipeError),
            mock.patch.object(commands, "_stop_all") as stop_all,
            mock.patch.object(commands, "_silence_stdout"),
            mock.patch("sys.stdout", new=io.StringIO()),
        ):
            code = commands._follow(cfg, Path(tempfile.gettempdir()) / "collector.log", None)
        self.assertEqual(code, commands.EXIT_OK)
        stop_all.assert_not_called()


if __name__ == "__main__":
    unittest.main()
