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

"""msmonitor_cli 进程回收单测：_stop_all、SIGTERM 回收、僵尸进程与 reap。

运行：python -m unittest discover -s test/ut/python -p "test_msmonitor_cli_process.py"
"""

import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

_PLUGIN_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", "plugin"))
sys.path.insert(0, _PLUGIN_DIR)

from msmonitor_cli import commands  # noqa: E402
from msmonitor_cli.config import MonitorConfig  # noqa: E402


class StopAllTest(unittest.TestCase):
    """_stop_all 是 ``msmonitor stop`` 与 ``--follow`` Ctrl+C 的公共路径。"""

    def setUp(self):
        super().setUp()
        self._stop_calls = []

    def _stop_all(self, running, socket_path=Path("/collector.sock"), send=(True, "")):
        state_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, state_dir, ignore_errors=True)
        cfg = MonitorConfig(state_dir=state_dir, output_dir=tempfile.gettempdir())
        with (
            mock.patch.object(
                commands,
                "_stop_processor",
                side_effect=lambda _cfg: self._stop_calls.append("processor") or 11,
            ),
            mock.patch.object(commands, "_running_pid", return_value=running),
            mock.patch.object(commands, "_socket_path", return_value=socket_path),
            mock.patch.object(
                commands, "_send_ctrl", side_effect=lambda *_: self._stop_calls.append("send_ctrl") or send
            ) as send_ctrl,
            mock.patch.object(
                commands, "_terminate", side_effect=lambda _pid: self._stop_calls.append("terminate")
            ) as terminate,
            mock.patch.object(commands, "_purge_runtime_files") as purge,
            mock.patch.object(commands, "_remove_started_config") as remove_config,
        ):
            result = commands._stop_all(cfg)
        return result, send_ctrl, terminate, purge, remove_config

    def test_stop_all_should_only_clean_state_when_collector_is_not_running(self):
        result, send_ctrl, terminate, purge, remove_config = self._stop_all(running=None)
        self.assertEqual(result, (11, None, True))
        # collector 已不在时也要等 processor 收尾，不能跳过直接清状态
        self.assertEqual(self._stop_calls, ["processor"])
        send_ctrl.assert_not_called()
        terminate.assert_not_called()
        purge.assert_called_once()
        remove_config.assert_called_once()

    def test_stop_all_should_send_stop_config_then_reap_collector_when_running(self):
        result, send_ctrl, terminate, purge, remove_config = self._stop_all(running=22)
        self.assertEqual(result, (11, 22, True))
        # 停止顺序是业务约定：先发停止配置让训练进程收到，再回收 collector，最后等 processor 收尾
        self.assertEqual(self._stop_calls, ["send_ctrl", "terminate", "processor"])
        send_ctrl.assert_called_once_with(Path("/collector.sock"), {"enabled": False})
        terminate.assert_called_once_with(22)
        purge.assert_called_once()
        remove_config.assert_called_once()

    def test_stop_all_should_report_undelivered_config_when_socket_is_missing(self):
        result, send_ctrl, terminate, _, _ = self._stop_all(running=22, socket_path=None)
        self.assertEqual(result, (11, 22, False))
        send_ctrl.assert_not_called()
        terminate.assert_called_once_with(22)

    def test_stop_all_should_report_undelivered_config_when_collector_does_not_ack(self):
        result, _, terminate, _, _ = self._stop_all(running=22, send=(False, "timeout"))
        self.assertEqual(result, (11, 22, False))
        terminate.assert_called_once_with(22)


class TerminateTest(unittest.TestCase):
    """子进程回收：SIGTERM 后必须真正退出。"""

    @unittest.skipUnless(os.name == "posix", "requires POSIX signals")
    def test_terminate_should_reap_child_when_running(self):
        proc = subprocess.Popen(  # pylint: disable=consider-using-with
            [sys.executable, "-c", "import time; time.sleep(30)"]
        )
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        commands._terminate(proc.pid)
        proc.wait(timeout=5)
        self.assertIsNotNone(proc.returncode)

    @staticmethod
    def _wait_zombie(pid: int, timeout_s: float = 5.0) -> None:
        """等到子进程退出但先不回收，让它停留在僵尸态。"""
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            try:
                if os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None:
                    return
            except ChildProcessError:
                return
            time.sleep(0.02)
        raise AssertionError("child did not exit in time")

    @unittest.skipUnless(sys.platform.startswith("linux"), "requires /proc and waitid")
    def test_pid_alive_should_report_unreaped_child_as_dead(self):
        # --follow 时 msmonitor 是子进程的父进程：子进程退出后是僵尸态，os.kill(pid, 0) 仍成功
        proc = subprocess.Popen([sys.executable, "-c", "pass"])  # pylint: disable=consider-using-with
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        self._wait_zombie(proc.pid)
        self.assertEqual(commands._proc_state(proc.pid), "Z")
        self.assertFalse(commands._pid_alive(proc.pid))
        proc.wait()
        self.assertFalse(commands._pid_alive(proc.pid))

    @unittest.skipUnless(sys.platform.startswith("linux"), "requires /proc and waitid")
    def test_terminate_should_not_wait_for_unreaped_child(self):
        proc = subprocess.Popen([sys.executable, "-c", "pass"])  # pylint: disable=consider-using-with
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        self._wait_zombie(proc.pid)
        started = time.time()
        commands._terminate(proc.pid)
        self.assertLess(time.time() - started, 1.0)
        proc.wait()

    @unittest.skipUnless(hasattr(os, "waitid"), "requires waitid")
    def test_reap_should_collect_exited_child_and_ignore_others(self):
        commands._reap(None)
        commands._reap(os.getppid())
        proc = subprocess.Popen([sys.executable, "-c", "pass"])  # pylint: disable=consider-using-with
        self._wait_zombie(proc.pid)
        commands._reap(proc.pid)
        with self.assertRaises(ChildProcessError):
            os.waitpid(proc.pid, os.WNOHANG)
        proc.wait()


if __name__ == "__main__":
    unittest.main()
