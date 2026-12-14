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

* 收到 ``ctxt`` / ``req`` / 状态上报 → 登记客户端（随机 UUID 即身份）并记录消息
                                里的 pid；``ctxt`` 是训练注册（每训练一次，来自抢到
                                共享内存的 rank 的监控子进程），``ctxt`` 不回包
* 收到 ``req``                → 回内存里的 KEY=VALUE 文本，同一客户端只回一次；
                                尚未下发配置或不在本次下发范围内时回空串
* 收到 ``ctrl``               → 由 ``msmonitor collect start/stop`` 直连本 socket 下发，
                                更新内存配置并回 ack

客户端存活以消息里的 pid 为准（``/proc/<pid>`` 是否存在），进程退出后即时出
快照；pid 无法判定（解析不出 pid、非 Linux）时退回 TTL：超过
``KNOWN_CLIENT_TTL_S`` 没有消息才视为已退出。

配置只存在于本进程内存，与 dynolog daemon 的 ``jobs_`` 语义一致，没有配置文件轮询。
``collect start`` 只投递给当时已注册的客户端，新一轮训练必须重新下发才会采集。

``stop`` 只切配置、不杀进程：PTA 只有收到 ``NPU_MONITOR_STOP=true`` 才会停
MSPTI 采集，所以本进程收到 ``enabled=false`` 后继续常驻应答，保证任意轮询
间隔的 rank 都能拿到停止配置。回收进程只能由 ``msmonitor stop`` 触发。
"""

from __future__ import annotations

import json
import logging
import os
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

# payload 是 C++ 结构体原样透传，各消息里发送者 pid 的固定偏移：
#   ctxt -> NpuContext{int32 npu, pid_t pid, int64 jobId}
#   req  -> NpuRequest{int32 type, int32 pidSize, int64 jobId, int32 pids[]}，
#           pids[0] 是发送者自身（GetPids 从当前进程开始）
#   其他 -> NpuStatus{... int32 pid ...}
_PID_OFFSET_CTXT = 4
_PID_OFFSET_DEFAULT = 16
# 单个客户端条目：(最近消息的 monotonic 时间, pid)
ClientEntry = Tuple[float, Optional[int]]


def _parse_client_pid(msg_type: str, payload: bytes) -> Optional[int]:
    """从 payload 里取出客户端 pid；解析不了返回 None（退回 TTL 判定）。"""
    offset = _PID_OFFSET_CTXT if msg_type == MSG_CTXT else _PID_OFFSET_DEFAULT
    if not isinstance(payload, (bytes, bytearray)) or len(payload) < offset + 4:
        return None
    (pid,) = struct.unpack_from("<i", payload, offset)
    return pid if pid > 0 else None


def _pid_alive(pid: Optional[int]) -> Optional[bool]:
    """pid 是否存活；None 表示无法判定（pid 未知、无 /proc），交给 TTL 兜底。

    只区分"进程还在"和"进程没了"：pid 被别的进程复用同样按存活处理。此时旧
    条目对应的进程已退出、不会再发消息，误判的后果只是给一个不存在的 src 多
    记一次布防，不影响配置实际下发。
    """
    if not pid or pid <= 0:
        return None
    if not os.path.isdir("/proc"):
        return None
    return os.path.exists("/proc/{}".format(pid))


def _observe_client(state: Dict[str, Optional[object]], src: str, pid: Optional[int]) -> None:
    """登记/刷新客户端；首个能解析出的 pid 保留下来，后续消息只刷新时间。

    同一 src 只对应一个进程，pid 不会变；先到的消息解析不出 pid 时，等后面
    能解析出的消息补上。
    """
    known = state.get("known")
    if not isinstance(known, dict):
        return
    prev_pid = known[src][1] if src in known else None
    known[src] = (time.monotonic(), prev_pid or pid)


def _active_clients(state: Dict[str, Optional[object]]) -> Set[str]:
    """近期活跃过的训练客户端；顺带摘除已确认退出的条目。

    进程存在与否以 ``/proc/<pid>`` 为准（即时）；pid 未知或无法判定时按 TTL
    兜底。两者都用 monotonic 时钟，避免 NTP 跳变导致整体误判。
    """
    known = state.get("known") or {}
    deadline = time.monotonic() - KNOWN_CLIENT_TTL_S
    active = {src for src, (seen, pid) in known.items() if _pid_alive(pid) is not False and seen >= deadline}
    state["known"] = {src: entry for src, entry in known.items() if src in active}
    return active


def _ctrl_ack(doc: Dict[str, Optional[object]], state: Dict[str, Optional[object]]) -> str:
    """ctrl 生效后的 ack 文本；start 附带 armed 数量，供 CLI 暴露空快照。"""
    if doc.get("enabled"):
        return "ok armed={}".format(len(state.get("armed") or ()))
    return "ok"


def apply_ctrl(state: Dict[str, Optional[object]], doc) -> bool:
    """把 CLI 下发的控制消息应用到内存状态；返回是否已生效。"""
    if not isinstance(doc, dict):
        return False
    if "group_request" in doc:
        if not state.get("enabled") or doc["group_request"] is not True:
            return False
        state["group_reply"] = "is_valid=true\nNPU_MONITOR_START=false\nMSMONITOR_GROUP_REQUEST=true"
        state["group_delivered"] = set()
        return True
    if doc.get("enabled"):
        reply = doc.get("reply")
        if not reply:
            return False
        state["reply"] = reply
        if doc.get("marker_added") is True:
            logging.warning(
                "Marker activity is required for step-based Trace and metrics and was enabled automatically."
            )
        state["stop_reply"] = doc.get("stop_reply") or state.get("stop_reply")
        # 只投递给下发那一刻仍活跃的客户端，新一轮训练需重新 collect start
        state["armed"] = _active_clients(state)
        if not state["armed"]:
            logging.warning(
                "no training process has registered yet; run 'msmonitor collect start' "
                "again after training processes register"
            )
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

    采集启用时只投递给 ``armed`` 内的客户端，新客户端拿空串直到再次 collect start。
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
    harden_output(sys.stdout, sys.stderr)
    state_dir = STATE_DIR
    state_dir.mkdir(parents=True, exist_ok=True)

    from msmonitor_cli import msmonitor_cli_C as ipc  # pylint: disable=no-name-in-module

    if not ipc.serve_start("dynolog"):
        print(
            "failed to start msmonitor collector",
            file=sys.stderr,
        )
        return 1

    # The native IPC endpoint uses the account home even when HOME is overridden.
    sock_path = Path(pwd.getpwuid(os.getuid()).pw_dir) / "{}.sock".format(ipc.serve_name())
    (state_dir / SOCKET_FILE).write_text(str(sock_path), encoding="utf-8")
    (state_dir / READY_FILE).write_text(str(os.getpid()), encoding="utf-8")
    print(
        "=== msmonitor collector start {} pid={} socket={} ===".format(
            time.strftime("%Y-%m-%d %H:%M:%S"), os.getpid(), sock_path
        ),
        flush=True,
    )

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
                    print("ctrl from {}: bad payload".format(src), flush=True)
                    continue
                ok = apply_ctrl(state, doc)
                ack = _ctrl_ack(doc, state) if ok else "err:incomplete"
                ipc.serve_reply(src, MSG_CTRL, ack)
                # 把收到的配置压成一行写入日志，排查"配置有没有到、内容是什么"只看这里
                print(
                    "ctrl from {}: enabled={} result={} reply={}".format(
                        src,
                        doc.get("enabled"),
                        ack,
                        " ".join(str(doc.get("reply") or "").split()),
                    ),
                    flush=True,
                )
                continue

            if msg_type == MSG_CTXT:
                pid = _parse_client_pid(msg_type, payload)
                logging.info("Training registered (src=%s, pid=%s)", src, pid)
                _observe_client(state, src, pid)
                continue

            # 只登记训练侧客户端；ctrl 的 src 是 msmonitorctl<pid>，不参与注册快照
            _observe_client(state, src, _parse_client_pid(msg_type, payload))
            # Deliver start/stop before a metadata request. 采集启用后只投递给 armed
            # 内的客户端，stop 配置仍覆盖晚加入者；同一客户端每版配置只回一次
            if msg_type == MSG_REQ:
                reply, delivered = _pending_reply(state, src)
                if ipc.serve_reply(src, msg_type, reply) and delivered is not None:
                    delivered.add(src)
    finally:
        ipc.serve_stop()
        remove_state_files(str(state_dir), (READY_FILE, SOCKET_FILE))
    return 0


if __name__ == "__main__":
    sys.exit(main())
