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
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

_PLUGIN_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", "plugin"))
sys.path.insert(0, _PLUGIN_DIR)

from msmonitor_cli import collector  # noqa: E402
from msmonitor_cli import commands  # noqa: E402


def _entry(seen=None, pid=None):
    return (time.monotonic() if seen is None else seen, pid, None)


class CollectorTest(unittest.TestCase):
    def test_only_implicit_marker_logs_a_warning(self):
        state = {"known": {"node-a": _entry()}}
        start = {"enabled": True, "reply": "start", "stop_reply": "stop"}
        with self.assertLogs(level="WARNING") as logs:
            collector.apply_ctrl(state, {**start, "marker_added": True})
            collector.apply_ctrl(state, {"enabled": False})
            collector.apply_ctrl(state, {**start, "marker_added": False})
        self.assertEqual(len(logs.records), 1)
        self.assertIn("Marker activity is required", logs.records[0].getMessage())

    def test_group_request_preserves_start_and_stop_delivery(self):
        state = {"known": {"worker": _entry()}}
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

    def test_early_start_waits_for_first_poll_and_includes_late_clients(self):
        state = {"known": {}}
        start = {"enabled": True, "reply": "start", "stop_reply": "stop"}
        with self.assertNoLogs(level="WARNING"):
            self.assertTrue(collector.apply_ctrl(state, start))
        self.assertEqual(collector._ctrl_ack(start, state), "ok waiting")
        # 首个客户端在配置下发成功前退出，后续客户端仍可开始采集。
        collector._observe_client(state, "lost", os.getpid())
        with mock.patch.object(collector, "_pid_alive", return_value=False):
            collector._observe_client(state, "a", os.getpid())
        self.assertTrue(collector.apply_ctrl(state, {"group_request": True}))
        for src in ("a", "b"):
            collector._observe_client(state, src, os.getpid())
            reply, delivered = collector._pending_reply(state, src)
            self.assertEqual(reply, "start")
            delivered.add(src)
            self.assertEqual(collector._pending_reply(state, src)[0], state["group_reply"])

    def test_reused_pid_cannot_keep_previous_run_active(self):
        state = {"known": {}}
        collector.apply_ctrl(state, {"enabled": True, "reply": "start"})
        stat = b"123 (train worker) S " + b"0 " * 18
        with mock.patch.object(Path, "read_bytes", return_value=stat + b"100") as read_stat:
            collector._observe_client(state, "old", 123)
            state["delivered"].add("old")
            read_stat.return_value = stat + b"200"
            collector._observe_client(state, "new", 123)
        self.assertEqual(collector._pending_reply(state, "new"), ("", None))

    def test_late_client_can_join_active_run_but_not_inherit_a_finished_run(self):
        state = {"known": {"a": _entry(pid=os.getpid())}}
        start = {"enabled": True, "reply": "start", "stop_reply": "stop"}
        collector.apply_ctrl(state, start)
        collector._observe_client(state, "b", os.getpid())
        self.assertEqual(collector._pending_reply(state, "b")[0], "start")
        with mock.patch.object(collector, "_pid_alive", return_value=False):
            collector._observe_client(state, "next", os.getpid())
        self.assertEqual(collector._pending_reply(state, "next"), ("", None))
        collector._observe_client(state, "next", os.getpid())
        self.assertEqual(collector._pending_reply(state, "next"), ("", None))
        collector.apply_ctrl(state, start)
        self.assertEqual(collector._pending_reply(state, "next")[0], "start")

    def test_stop_cancels_wait_and_a_new_start_supersedes_the_previous_one(self):
        state = {"known": {}}
        start = {"enabled": True, "reply": "old", "stop_reply": "stop"}
        collector.apply_ctrl(state, start)
        collector.apply_ctrl(state, {"enabled": False})
        collector._observe_client(state, "a", os.getpid())
        self.assertEqual(collector._pending_reply(state, "a")[0], "stop")
        self.assertFalse(state["armed"])
        collector.apply_ctrl(state, start)
        collector.apply_ctrl(state, {**start, "reply": "latest"})
        self.assertEqual(collector._pending_reply(state, "a")[0], "latest")

    def test_stale_clients_do_not_block_early_start(self):
        state = {"known": {"old": _entry(time.monotonic() - collector.KNOWN_CLIENT_TTL_S - 1)}}
        start = {"enabled": True, "reply": "start"}
        collector.apply_ctrl(state, start)
        self.assertEqual(state["known"], {})
        self.assertEqual(collector._ctrl_ack(start, state), "ok waiting")
        collector._observe_client(state, "new", os.getpid())
        self.assertEqual(collector._pending_reply(state, "new")[0], "start")

    def test_active_client_should_stay_in_the_snapshot_and_drop_expired_ones(self):
        now = time.monotonic()
        state = {"known": {"live-node": _entry(now), "dead-node": _entry(now - collector.KNOWN_CLIENT_TTL_S - 1)}}
        collector.apply_ctrl(state, {"enabled": True, "reply": "start", "stop_reply": "stop"})
        self.assertEqual(state["armed"], {"live-node"})
        self.assertEqual(state["known"], {"live-node": _entry(now)})

    def test_start_ctrl_ack_should_report_armed_count(self):
        state = {"known": {"node-a": _entry(), "node-b": _entry()}, "reply": None, "stop_reply": None}
        doc = {"enabled": True, "reply": "start", "stop_reply": "stop"}
        self.assertTrue(collector.apply_ctrl(state, doc))
        self.assertEqual(collector._ctrl_ack(doc, state), "ok armed=2")

    def test_parse_client_pid_should_read_each_payload_layout(self):
        # C++ 结构体原样透传：ctxt 的 pid 在偏移 4，req 的自身 pid 在 pids[0]（偏移 16），
        # 其余消息（状态上报）的 pid 在偏移 16
        self.assertEqual(collector._parse_client_pid("ctxt", struct.pack("<iiq", 0, 1234, 0)), 1234)
        req = struct.pack("<iiq", 0, 2, 0) + struct.pack("<ii", 1234, 1)
        self.assertEqual(collector._parse_client_pid("req", req), 1234)
        status = struct.pack("<iiiii", 0, 0, 0, 0, 1234) + b"\0" * 64
        self.assertEqual(collector._parse_client_pid("npuMonitorStatus", status), 1234)
        # 长度不足/无 pid 时退回 TTL
        self.assertIsNone(collector._parse_client_pid("ctxt", b""))
        self.assertIsNone(collector._parse_client_pid("req", b"\0" * 4))
        self.assertIsNone(collector._parse_client_pid("ctxt", struct.pack("<iiq", 0, 0, 0)))

    def test_ctxt_should_register_client_pid(self):
        state = {"known": {}}
        collector._observe_client(state, "poller", os.getpid())
        self.assertEqual(state["known"]["poller"][1], os.getpid())

    @unittest.skipUnless(os.path.isdir("/proc"), "requires /proc")
    def test_dead_client_should_leave_snapshot_immediately(self):
        # 进程退出（含崩溃，无 atexit 通知）后 pid 立即消失，不必等 300s TTL
        with subprocess.Popen([sys.executable, "-c", "pass"]) as proc:
            proc.wait()
            state = {"known": {"dead-node": _entry(pid=proc.pid)}}
            start = {"enabled": True, "reply": "start", "stop_reply": "stop"}
            self.assertTrue(collector.apply_ctrl(state, start))
        self.assertEqual(collector._ctrl_ack(start, state), "ok waiting")
        self.assertEqual(state["known"], {})

    @unittest.skipUnless(os.path.isdir("/proc"), "requires /proc")
    def test_alive_client_should_stay_in_snapshot(self):
        state = {"known": {"live-node": _entry(pid=os.getpid())}}
        self.assertEqual(collector._active_clients(state), {"live-node"})

    def test_unknown_pid_should_fall_back_to_ttl(self):
        # pid 解析不出来（旧版客户端/collector 重启后仅收到 req 等）时不能判死，
        # 交给 TTL 兜底，避免把活客户端误删
        state = {"known": {"no-pid": _entry(pid=None)}}
        self.assertEqual(collector._active_clients(state), {"no-pid"})

    def test_stop_reply_should_reach_clients_outside_the_armed_snapshot(self):
        state = {"known": {"node-a": _entry()}}
        collector.apply_ctrl(state, {"enabled": True, "reply": "start", "stop_reply": "stop"})
        collector.apply_ctrl(state, {"enabled": False})
        self.assertEqual(state["reply"], "stop")
        # 停止配置对任何客户端都下发：晚注册的也能停
        self.assertEqual(collector._pending_reply(state, "node-b"), ("stop", state["delivered"]))

    def test_stop_without_stop_reply_should_not_resend_the_start_reply(self):
        # stop 分支必须无条件切换 reply 并清空 armed：否则残留的 start 配置在
        # stop 后被再次下发（enabled=False 跳过 armed 判定），把采集重新拉起来
        state = {
            "known": {"node-a": _entry()},
            "reply": "start",
            "stop_reply": None,
            "armed": {"node-a"},
            "enabled": True,
            "delivered": {"node-a"},
        }
        self.assertTrue(collector.apply_ctrl(state, {"enabled": False}))
        self.assertIsNone(state["reply"])
        self.assertEqual(state["armed"], set())
        self.assertEqual(collector._pending_reply(state, "node-a"), ("", None))

    def test_armed_client_should_receive_config_only_once_per_collect_start(self):
        state = {"known": {"node-a": _entry()}}
        collector.apply_ctrl(state, {"enabled": True, "reply": "start", "stop_reply": "stop"})
        _, delivered = collector._pending_reply(state, "node-a")
        delivered.add("node-a")
        # 取过一次后，同一次 collect start 内不再重复下发（无群组应答可发）
        self.assertEqual(collector._pending_reply(state, "node-a"), ("", None))

    def test_group_reply_should_be_delivered_only_once(self):
        # 群组应答每个客户端只发一次：重复下发会让监控进程每个 step 都写共享内存
        state = {"known": {"node-a": _entry()}}
        collector.apply_ctrl(state, {"enabled": True, "reply": "start", "stop_reply": "stop"})
        _, delivered = collector._pending_reply(state, "node-a")
        delivered.add("node-a")

        self.assertTrue(collector.apply_ctrl(state, {"group_request": True}))
        reply, group_delivered = collector._pending_reply(state, "node-a")
        self.assertEqual(reply, state["group_reply"])
        group_delivered.add("node-a")

        # 拿过一次后不能再拿，否则每轮轮询都会重复写共享内存
        self.assertEqual(collector._pending_reply(state, "node-a"), ("", None))

    def test_apply_ctrl_should_reject_start_without_reply(self):
        state = {"reply": None, "stop_reply": None}
        self.assertFalse(collector.apply_ctrl(state, {"enabled": True}))

    def test_apply_ctrl_should_clear_delivered_when_started(self):
        state = {"reply": None, "stop_reply": None, "delivered": {b"rank0"}, "known": {"rank0": _entry()}}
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

    @unittest.skipUnless(sys.platform.startswith("linux"), "requires pwd module")
    def test_control_before_registration_retries_failed_reply_and_deduplicates(self):
        ctrl = json.dumps({"enabled": True, "reply": "start", "stop_reply": "stop"}).encode()
        req = ("req", struct.pack("<iiqi", 0, 1, 0, os.getpid()), "worker")
        messages = [
            ("npuMonitorStatus", struct.pack("<iiiii", 0, 0, 0, 0, os.getpid()), "unregistered"),
            ("ctrl", ctrl, "msmonitorctl123"),
            ("ctxt", struct.pack("<iiq", 0, os.getpid(), 0), "worker"),
            req,
            req,
            req,
            ("ctrl", b'{"enabled":false}', "msmonitorctl123"),
            req,
        ]
        stop = mock.Mock()
        stop.is_set.side_effect = [False] * len(messages) + [True]
        ipc = mock.Mock()
        ipc.serve_name.return_value = "dynolog"
        ipc.serve_poll.side_effect = messages
        ipc.serve_reply.side_effect = [True, False, True, True, True, True]
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.dict(sys.modules, {"msmonitor_cli.msmonitor_cli_C": ipc}),
            mock.patch.object(collector, "STATE_DIR", Path(tmp)),
            mock.patch.object(collector, "install_stop_signals", return_value=stop),
            mock.patch("sys.stdout", new=io.StringIO()),
        ):
            self.assertEqual(collector.main(), 0)
        replies = [call.args[2] for call in ipc.serve_reply.call_args_list]
        self.assertEqual(replies, ["ok waiting", "start", "start", "", "ok", "stop"])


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
