# Copyright (c) 2026 Huawei Technologies Co.,Ltd.
# MindStudio is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""msmonitor 采集控制进程（collector）。

在 ``$HOME/dynolog[_<uid>].sock`` 上应答训练侧 PTA 监控进程：

* 收到 ``ctxt`` / ``req``       → 按 UUID 登记客户端。注册不回包，状态上报只刷新已知客户端
* 收到 ``req``                → 回内存里的 KEY=VALUE 文本，同一客户端只回一次；
                                尚未下发配置或不在本次下发范围内时回空串
* 收到 ``ctrl``               → 由 ``msmonitor collect start/stop`` 直连本 socket 下发，
                                更新内存配置并回 ack

按 PID 和进程启动时间识别客户端。无法确认进程身份时，按最近消息时间和
``KNOWN_CLIENT_TTL_S`` 判断是否过期。

配置只存在于本进程内存。训练前或训练过程中均可下发配置，客户端在下一次轮询时获取。
训练前下发时，首个客户端在发送成功前退出不影响后续客户端。
本轮仍有活跃客户端时允许迟到的客户端加入。全部退出后，新一轮训练需重新下发。

``stop`` 只切配置、不杀进程：PTA 只有收到 ``NPU_MONITOR_STOP=true`` 才会停
MSPTI 采集，所以本进程收到 ``enabled=false`` 后继续常驻应答，保证任意轮询
间隔的 rank 都能拿到停止配置。回收进程只能由 ``msmonitor stop`` 触发。
"""

from __future__ import annotations

import json
import logging
import os
import re
import struct
import sys
import time
from pathlib import Path
from typing import Dict, Optional, Set, Tuple

from .config import (
    DEFAULT_STATE_DIR,
    READY_FILE,
    SOCKET_FILE,
    install_stop_signals,
    remove_state_files,
)
from .render import harden_output

STATE_DIR = Path(os.path.expanduser(DEFAULT_STATE_DIR))
# 空队列时的等待间隔。消息本身由训练进程按需请求，50ms 延迟无感，
# 相比 1ms 忙轮询把空闲系统调用降到 1/50。
POLL_INTERVAL_S = 0.05
# 客户端存活判定的兜底时长：pid 不可判定（解析不出 pid、非 Linux）时，超过该
# 时长没有消息即视为已退出，不再计入 collect start 快照。
# 活客户端最大消息间隔约 50s（torch_npu dynamic profiling 的监控进程独立于
# 训练 step 轮询，间隔钳位在 [1, 50]s，dynamic_profile.py _max_poll_interval=50），
# 300s 留 6 倍余量。
KNOWN_CLIENT_TTL_S = 300


MSG_CTRL = "ctrl"
MSG_REQ = "req"
MSG_CTXT = "ctxt"
MSG_MONITOR_STATUS = "npuMonitorStatus"

# payload 是 C++ 结构体原样透传，各消息里发送者 pid 的固定偏移：
#   ctxt -> NpuContext{int32 npu, pid_t pid, int64 jobId}
#   req  -> NpuRequest{int32 type, int32 pidSize, int64 jobId, int32 pids[]}，
#           pids[0] 是发送者自身（GetPids 从当前进程开始）
#   其他 -> NpuStatus{... int32 pid ...}
_PID_OFFSET_CTXT = 4
_PID_OFFSET_DEFAULT = 16
_EXITED = -1
_MSPTI_FLUSH_FAILED = -2
# NpuStatus.extended and rankId. Older packets do not carry a global rank.
_MONITOR_EXT_OFFSET = 80


def _parse_client_pid(msg_type: str, payload: bytes) -> Optional[int]:
    """从 payload 里取出客户端 pid；解析不了返回 None（退回 TTL 判定）。"""
    offset = _PID_OFFSET_CTXT if msg_type == MSG_CTXT else _PID_OFFSET_DEFAULT
    if not isinstance(payload, (bytes, bytearray)) or len(payload) < offset + 4:
        return None
    (pid,) = struct.unpack_from("<i", payload, offset)
    return pid if pid > 0 else None


def _pid_start_time(pid: Optional[int]) -> Optional[int]:
    """返回进程启动时刻。已退出返回 _EXITED，无法判定时返回 None。"""
    if not pid:
        return None
    try:
        # comm 可能包含空格和括号。最后一个 ')' 后从字段 3 开始，starttime 是字段 22。
        fields = Path(f"/proc/{pid}/stat").read_bytes().rsplit(b")", 1)[1].split()
        return _EXITED if fields[0] == b"Z" else int(fields[19])
    except FileNotFoundError:
        return _EXITED if os.path.isdir("/proc") else None
    except (OSError, IndexError, ValueError):
        return None


def _pid_alive(pid: Optional[int], started: Optional[int]) -> bool:
    current = _pid_start_time(pid)
    return current != _EXITED and (started is None or current is None or current == started)


def _observe_client(state: Dict[str, Optional[object]], src: str, pid: Optional[int]) -> None:
    """首次获取 PID 时记录进程启动时间，常规轮询只更新时间戳。"""
    known = state["known"]
    _, prev_pid, started = known.get(src, (None, None, None))
    if pid and not prev_pid:
        started = _pid_start_time(pid)
        if started == _EXITED:
            return
    if state.get("enabled") and src not in known:
        # 训练前启动时，首次成功下发前允许替换已退出的客户端。
        waiting = state["early_start"] and not state["delivered"]
        armed = state["armed"]
        if waiting or not armed.isdisjoint(_active_clients(state)):
            armed.add(src)
    known[src] = (time.monotonic(), prev_pid or pid, started)


def _active_clients(state: Dict[str, Optional[object]]) -> Set[str]:
    """剔除已退出、PID 被复用或超过消息时限的客户端。"""
    known = state.setdefault("known", {})
    deadline = time.monotonic() - KNOWN_CLIENT_TTL_S
    active = {src for src, (seen, pid, started) in known.items() if seen >= deadline and _pid_alive(pid, started)}
    for stale in known.keys() - active:
        del known[stale]
    return active


class _Collection:
    """Track successful start deliveries and actual writers separately for PTA shared-memory polling."""

    def __init__(self):
        self.pollers = {}
        self.parents = {}
        self.writers = {}
        self.idle = set()
        self.ranks = {}
        self.flush_failed = set()

    def started(self, src, identity, request):
        self.pollers[src] = identity
        # NpuRequest.pids[1] is the training parent of PTA's forked poller.
        if len(request) >= 24 and struct.unpack_from("<i", request, 4)[0] >= 2:
            parent = struct.unpack_from("<i", request, 20)[0]
            if parent > 1:
                self.parents[src] = (parent, _pid_start_time(parent))

    def _poller(self, src, pid):
        if src in self.pollers:
            return src
        return next((name for name, (parent, _) in self.parents.items() if parent == pid), None)

    def monitor_status(self, src, pid, payload, stopped):
        if not self.pollers or not pid:
            return
        status = struct.unpack_from("<i", payload)[0]
        key = (src, pid)
        if len(payload) >= _MONITOR_EXT_OFFSET + 8:
            extended, rank = struct.unpack_from("<ii", payload, _MONITOR_EXT_OFFSET)
            if extended == 2 and rank >= 0:
                self.ranks[key] = rank
        if status == 1:
            self.writers.setdefault(key, _pid_start_time(pid))
            self.idle.discard(key)
        elif status in (0, _MSPTI_FLUSH_FAILED):
            # Registration also sends IDLE. Only accept it after stop delivery.
            poller = self._poller(src, pid)
            if poller is None:
                if key not in self.writers or stopped.isdisjoint(self.pollers):
                    return
            elif poller not in stopped:
                return
            elif key not in self.writers and poller in self.parents:
                # Stop can replace start in shared memory before training observes it.
                parent, started = self.parents[poller]
                if parent == pid and _pid_alive(parent, started):
                    key = (poller, self.pollers[poller][0])
            self.idle.add(key)
            if status == _MSPTI_FLUSH_FAILED:
                self.flush_failed.add((src, pid))

    def pending(self, stopped):
        shared = {
            self._poller(src, pid)
            for src, pid in self.writers
            if src not in self.pollers or self.pollers[src][0] != pid
        }
        # A sibling rank need not be the poller's parent. Only infer its poller when unique.
        if len(self.pollers) == 1 and None in shared:
            shared = self.pollers
        waiting = {
            (src, pid)
            for src, (pid, started) in self.pollers.items()
            if (src not in stopped or (src not in shared and (src, pid) not in self.idle)) and _pid_alive(pid, started)
        }
        waiting.update(
            key for key, started in self.writers.items() if key not in self.idle and _pid_alive(key[1], started)
        )
        return waiting

    def describe(self, clients):
        # Bound control replies even for a large local worker pool.
        labels = [f"rank={self.ranks.get(key, '?')} pid={key[1]}" for key in sorted(clients)[:32]]
        if len(clients) > len(labels):
            labels.append(f"and {len(clients) - len(labels)} more")
        return ", ".join(labels)


def _ctrl_ack(doc: Dict[str, Optional[object]], state: Dict[str, Optional[object]]) -> str:
    """启动应答区分等待注册和已有活跃客户端。"""
    if "stop_status" in doc or "stop_id" in doc:
        collection = state.get("collection")
        pending = collection.pending(state["delivered"]) if collection else set()
        if pending:
            return f"ok pending={len(pending)} {collection.describe(pending)}"
        # Do not release the current collection until the CLI has a terminal processor result.
        if "stop_status" in doc and doc.get("complete"):
            state.pop("stop_id")
        if collection and collection.flush_failed:
            return f"ok pending=0 MSPTI flush failed for {collection.describe(collection.flush_failed)}"
        return "ok pending=0"
    if doc.get("enabled"):
        count = len(state["armed"])
        return f"ok armed={count}" if count else "ok waiting"
    return "ok"


def apply_ctrl(state: Dict[str, Optional[object]], doc) -> bool:
    """把 CLI 下发的控制消息应用到内存状态；返回是否已生效。"""
    if not isinstance(doc, dict):
        return False
    if "stop_status" in doc:
        return (
            "stop_id" in state
            and doc["stop_status"] == state["stop_id"]
            and doc.keys() <= {"stop_status", "complete"}
            and isinstance(doc.get("complete", False), bool)
        )
    if "stop_id" in doc:
        stop_id = doc["stop_id"]
        if (
            doc.get("enabled") is not False
            or "group_request" in doc
            or not isinstance(stop_id, str)
            or not re.fullmatch("[0-9a-fA-F]{32}", stop_id)
        ):
            return False
        state["stop_id"] = stop_id
        if not state.get("enabled"):
            # A repeated stop must not clear the set of already notified clients.
            return True
    if "group_request" in doc:
        if not state.get("enabled") or doc["group_request"] is not True:
            return False
        state["group_reply"] = "is_valid=true\nNPU_MONITOR_START=false\nMSMONITOR_GROUP_REQUEST=true"
        state["group_delivered"] = set()
        return True
    if doc.get("enabled"):
        reply = doc.get("reply")
        if not reply or "stop_id" in state:
            return False
        # Reconfiguring a running collection must retain clients that received the previous start.
        if not state.get("enabled"):
            state["collection"] = _Collection()
        state["reply"] = reply
        if doc.get("marker_added") is True:
            logging.warning(
                "Marker activity is required for step-based Trace and metrics and was enabled automatically."
            )
        state["stop_reply"] = doc.get("stop_reply") or state.get("stop_reply")
        state["armed"] = _active_clients(state)
        state["early_start"] = not state["armed"]
    else:
        # stop：沿用 start 时下发的 stop_reply，保证 rank 收到的是完整停止配置；
        # 停止配置对任何客户端都下发，晚到的 rank 也能停。没有 stop_reply 时必须
        # 无条件置空 reply 并清空 armed，否则残留的 start 配置会在 stop 后被
        # 再次下发（enabled=False 跳过 armed 判定），等于把采集重新拉起来
        state["reply"] = state.get("stop_reply")
        state["armed"] = set()
    state["group_reply"] = ""
    state["group_delivered"] = set()
    state["enabled"] = bool(doc.get("enabled"))
    # 配置切换后，所有 rank 需要重新取一次
    state.setdefault("delivered", set()).clear()
    return True


def _pending_reply(state: Dict[str, Optional[object]], src: str) -> Tuple[str, Optional[Set[str]]]:
    """该客户端本次轮询的应答；文本为空表示不回，集合为 None 表示不标记去重。

    采集启用时只投递给本轮训练的客户端。
    """
    if state.get("enabled") and src not in state.get("armed", set()):
        return "", None
    if src in state["delivered"]:
        group_reply = state.get("group_reply") or ""
        group_delivered = state.get("group_delivered", set())
        if not group_reply or src in group_delivered:
            return "", None
        return group_reply, group_delivered
    reply = state["reply"]
    if not reply:
        return "", None
    return reply, state["delivered"]


def main() -> int:
    import pwd

    # 日志文件编码装不下中文时用转义代替抛异常，避免日志行里的路径让子进程直接退出
    # 两入口的日志初始化样板有意保持一致，屏蔽 duplicate-code
    # pylint: disable=duplicate-code
    harden_output(sys.stdout, sys.stderr)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    # pylint: enable=duplicate-code
    state_dir = STATE_DIR
    state_dir.mkdir(parents=True, exist_ok=True)

    from msmonitor_cli import msmonitor_cli_C as ipc  # pylint: disable=no-name-in-module

    if not ipc.serve_start("dynolog"):
        logging.error("failed to start msmonitor collector")
        return 1

    # The native IPC endpoint uses the account home even when HOME is overridden.
    sock_path = Path(pwd.getpwuid(os.getuid()).pw_dir) / "{}.sock".format(ipc.serve_name())
    (state_dir / SOCKET_FILE).write_text(str(sock_path), encoding="utf-8")
    (state_dir / READY_FILE).write_text(str(os.getpid()), encoding="utf-8")
    logging.info("=== msmonitor collector start pid=%s socket=%s ===", os.getpid(), sock_path)

    stop = install_stop_signals()

    state: Dict[str, Optional[object]] = {
        "reply": None,
        "stop_reply": None,
        "delivered": set(),
        "known": {},
        "armed": set(),
    }
    try:
        while not stop.is_set():
            msg = ipc.serve_poll()
            if msg is None:
                time.sleep(POLL_INTERVAL_S)
                continue

            msg_type, payload, src = msg
            if msg_type == MSG_CTRL:
                try:
                    doc = json.loads(payload)
                except (TypeError, ValueError):
                    ipc.serve_reply(src, MSG_CTRL, "err:bad payload")
                    logging.info("ctrl from %s: bad payload", src)
                    continue
                ok = apply_ctrl(state, doc)
                if ok:
                    ack = _ctrl_ack(doc, state)
                elif isinstance(doc, dict) and doc.get("enabled") and "stop_id" in state:
                    ack = "err:previous collection is stopping. Retry msmonitor collect stop before starting again"
                else:
                    ack = "err:incomplete"
                ipc.serve_reply(src, MSG_CTRL, ack)
                if not isinstance(doc, dict) or "stop_status" in doc:
                    continue
                # 把收到的命令压成一行写入日志，排查"命令有没有到、内容是什么"只看这里；
                # enabled 转成可读命令名，reply 原样保留并套双引号，便于和前后字段区分
                command = (
                    "group_request"
                    if "group_request" in doc
                    else ("collect_start" if doc.get("enabled") else "collect_stop")
                )
                logging.info(
                    "ctrl from %s: cmd=%s result=%s reply=\"%s\"",
                    src,
                    command,
                    ack,
                    " ".join(str(doc.get("reply") or "").split()),
                )
                continue

            pid = _parse_client_pid(msg_type, payload)
            if msg_type == MSG_MONITOR_STATUS and "collection" in state:
                stopped = set() if state.get("enabled") else state["delivered"]
                state["collection"].monitor_status(src, pid, payload, stopped)
            # 只有注册和配置轮询可以加入本轮采集，状态上报只刷新已知客户端。
            if msg_type not in (MSG_CTXT, MSG_REQ) and src not in state["known"]:
                continue
            _observe_client(state, src, pid)
            if msg_type == MSG_CTXT:
                logging.info("Training registered (src=%s, pid=%s)", src, pid)
            if msg_type == MSG_REQ:
                reply, delivered = _pending_reply(state, src)
                if ipc.serve_reply(src, msg_type, reply) and delivered is not None:
                    delivered.add(src)
                    if state.get("enabled") and delivered is state["delivered"]:
                        state["collection"].started(src, state["known"][src][1:], payload)
    finally:
        ipc.serve_stop()
        remove_state_files(str(state_dir), (READY_FILE, SOCKET_FILE))
    return 0


if __name__ == "__main__":
    sys.exit(main())
