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

"""msmonitor_cli collector 单测：内存状态机、控制通道帧格式与非 UTF-8 日志输出。

运行：python -m unittest discover -s test/ut/python -p "test_msmonitor_cli_collector.py"
"""

import io
import json
import os
import socket
import struct
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

_PLUGIN_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", "plugin"))
sys.path.insert(0, _PLUGIN_DIR)

from msmonitor_cli import collector  # noqa: E402
from msmonitor_cli import commands  # noqa: E402


class CollectorTest(unittest.TestCase):
    def test_only_implicit_marker_logs_a_warning(self):
        state = {}
        start = {"enabled": True, "reply": "start", "stop_reply": "stop"}
        with self.assertLogs(level="WARNING") as logs:
            collector.apply_ctrl(state, {**start, "marker_added": True})
            collector.apply_ctrl(state, {"enabled": False})
            collector.apply_ctrl(state, {**start, "marker_added": False})
        self.assertEqual(len(logs.records), 1)
        self.assertIn("Marker activity is required", logs.records[0].getMessage())

    def test_group_request_preserves_start_and_stop_delivery(self):
        state = {}
        collector.apply_ctrl(state, {"enabled": True, "reply": "start", "stop_reply": "stop"})
        state["delivered"].add("worker")
        self.assertTrue(collector.apply_ctrl(state, {"group_request": True}))
        self.assertEqual(state["reply"], "start")
        self.assertEqual(state["delivered"], {"worker"})
        self.assertIn("NPU_MONITOR_START=false", state["group_reply"])
        self.assertIn("MSMONITOR_GROUP_REQUEST=true", state["group_reply"])
        state["group_delivered"].add("worker")
        self.assertTrue(collector.apply_ctrl(state, {"group_request": True}))
        self.assertFalse(state["group_delivered"])
        collector.apply_ctrl(state, {"enabled": False})
        self.assertFalse(collector.apply_ctrl(state, {"group_request": True}))
        self.assertEqual(state["reply"], "stop")
        self.assertFalse(state["group_reply"])

    def test_apply_ctrl_should_store_reply_when_started(self):
        state = {"reply": None, "stop_reply": None}
        ok = collector.apply_ctrl(
            state,
            {
                "enabled": True,
                "reply": "is_valid=true",
                "stop_reply": "is_valid=true\nNPU_MONITOR_STOP=true",
            },
        )
        self.assertTrue(ok)
        self.assertEqual(state["reply"], "is_valid=true")
        self.assertEqual(state["stop_reply"], "is_valid=true\nNPU_MONITOR_STOP=true")

    def test_apply_ctrl_should_switch_to_stop_reply_when_stopped(self):
        state = {"reply": "start", "stop_reply": "stop"}
        ok = collector.apply_ctrl(state, {"enabled": False})
        self.assertTrue(ok)
        self.assertEqual(state["reply"], "stop")

    def test_apply_ctrl_should_reject_start_without_reply(self):
        state = {"reply": None, "stop_reply": None}
        self.assertFalse(collector.apply_ctrl(state, {"enabled": True}))

    def test_apply_ctrl_should_clear_delivered_when_started(self):
        state = {"reply": None, "stop_reply": None, "delivered": {b"rank0"}}
        collector.apply_ctrl(state, {"enabled": True, "reply": "is_valid=true"})
        self.assertEqual(state["delivered"], set())

    def test_apply_ctrl_should_clear_delivered_when_stopped(self):
        state = {"reply": "start", "stop_reply": "stop", "delivered": {b"rank0"}}
        collector.apply_ctrl(state, {"enabled": False})
        self.assertEqual(state["delivered"], set())

    def test_is_module_alive_should_reject_absent_pid_when_given(self):
        self.assertFalse(commands._is_module_alive(-1, commands.COLLECTOR_MODULE))

    @unittest.skipUnless(os.path.isdir("/proc"), "requires /proc")
    def test_is_module_alive_should_reject_other_process_when_pid_reused(self):
        # 当前测试进程存活，但 cmdline 不含 collector 模块名
        self.assertFalse(commands._is_module_alive(os.getpid(), commands.COLLECTOR_MODULE))

    @unittest.skipUnless(sys.platform.startswith("linux"), "requires pwd module")
    def test_main_should_escape_unencodable_log_line_when_output_is_not_utf8(self):
        # collector 把收到的配置压成一行写日志；配置里的路径含中文、日志编码装不下时用转义输出
        raw = io.BytesIO()
        stream = io.TextIOWrapper(raw, encoding="ascii")
        stop = mock.Mock()
        stop.is_set.side_effect = [False, True]
        payload = json.dumps({"enabled": True, "reply": "NPU_MONITOR_LOG_FILE=/data/中文"}).encode("utf-8")
        messages = iter([("ctrl", payload, "src")])
        ipc = SimpleNamespace(
            serve_start=lambda _name: True,
            serve_name=lambda: "dynolog",
            serve_poll=lambda: next(messages, None),
            serve_reply=lambda *_args: True,
            serve_stop=lambda: None,
        )
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.dict(sys.modules, {"msmonitor_cli.msmonitor_cli_C": ipc}),
            mock.patch.object(collector, "STATE_DIR", Path(tmp)),
            mock.patch.object(collector, "install_stop_signals", return_value=stop),
            mock.patch.object(collector.time, "sleep"),
            mock.patch("sys.stdout", new=stream),
            mock.patch("sys.stderr", new=stream),
        ):
            self.assertEqual(collector.main(), 0)
            stream.flush()
        self.assertIn(b"\\u4e2d\\u6587", raw.getvalue())


@unittest.skipUnless(sys.platform.startswith("linux"), "requires abstract UNIX socket")
class CtrlChannelTest(unittest.TestCase):
    """_send_ctrl 的帧格式必须与 C++ Metadata 一致，并等待 collector ack。"""

    def test_send_ctrl_should_round_trip_frame_when_collector_replies(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "dynolog.sock"
            server = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
            server.bind(str(path))
            server.settimeout(5)
            received = {}

            def _serve():
                data, addr = server.recvfrom(commands.METADATA_SIZE + commands.MAX_IPC_MESSAGE_SIZE)
                size, msg_type = struct.unpack(commands.METADATA_FMT, data[: commands.METADATA_SIZE])
                received["type"] = msg_type.rstrip(b"\0")
                received["body"] = json.loads(data[commands.METADATA_SIZE : commands.METADATA_SIZE + size])
                server.sendto(struct.pack(commands.METADATA_FMT, 2, b"ctrl") + b"ok", addr)

            thread = threading.Thread(target=_serve)
            thread.start()
            try:
                ok, _ = commands._send_ctrl(path, {"enabled": True, "reply": "x"})
            finally:
                thread.join()
                server.close()

        self.assertTrue(ok)
        self.assertEqual(received["type"], b"ctrl")
        self.assertTrue(received["body"]["enabled"])


if __name__ == "__main__":
    unittest.main()
