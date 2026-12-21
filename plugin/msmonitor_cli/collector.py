# Copyright (c) 2026 Huawei Technologies Co.,Ltd.
# MindStudio is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""msmonitor collection control process (collector).

Serves the training-side PTA monitor process on ``$HOME/dynolog[_<uid>].sock``:

* ``ctxt`` / ``req``           -> register the client by UUID. Registration sends no reply;
                                 status reports only refresh known clients
* ``req``                      -> reply with the in-memory KEY=VALUE text, once per client;
                                 reply with an empty string when no config has been delivered
                                 or the client is not in the current delivery scope
* ``ctrl``                     -> sent directly to this socket by ``msmonitor collect start/stop``;
                                 updates the in-memory config and replies with an ack

Clients are identified by PID and process start time. When the process identity cannot be
confirmed, expiry is determined by the last message time and ``KNOWN_CLIENT_TTL_S``.

The configuration lives only in this process's memory. It can be delivered before or during
training, and clients pick it up on their next poll. When delivered before training, the
first client exiting before a successful send does not affect later clients. Late clients
may join while there are still active clients in the current round. After all clients exit,
a new training round needs a new config delivery.

``stop`` only switches the config and does not kill the process: PTA stops MSPTI collection
only after receiving ``NPU_MONITOR_STOP=true``, so this process keeps replying after it
receives ``enabled=false`` and every rank gets the stop config regardless of its poll
interval. Only ``msmonitor stop`` reclaims the process.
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
# Wait interval when the queue is empty. Messages are requested on demand by training
# processes, so a 50 ms delay is unnoticeable; compared with 1 ms busy polling, idle
# syscalls drop to 1/50.
POLL_INTERVAL_S = 0.05
# Fallback lifetime for client liveness: when the pid cannot be determined (pid not
# parseable, non-Linux), a client with no message for longer than this is treated as
# exited and excluded from the collect start snapshot.
# The maximum message interval of a live client is about 50s (the torch_npu dynamic
# profiling monitor process polls independently of training steps, with the interval
# clamped to [1, 50]s, dynamic_profile.py _max_poll_interval=50); 300s leaves 6x margin.
KNOWN_CLIENT_TTL_S = 300


MSG_CTRL = "ctrl"
MSG_REQ = "req"
MSG_CTXT = "ctxt"
MSG_MONITOR_STATUS = "npuMonitorStatus"

# The payload is a C++ struct passed through verbatim; the fixed offset of the sender pid
# in each message is:
#   ctxt -> NpuContext{int32 npu, pid_t pid, int64 jobId}
#   req  -> NpuRequest{int32 type, int32 pidSize, int64 jobId, int32 pids[]},
#           pids[0] is the sender itself (GetPids starts from the current process)
#   other -> NpuStatus{... int32 pid ...}
_PID_OFFSET_CTXT = 4
_PID_OFFSET_DEFAULT = 16
_EXITED = -1


def _parse_client_pid(msg_type: str, payload: bytes) -> Optional[int]:
    """Extract the client pid from the payload; return None if it cannot be parsed (falls back to TTL)."""
    offset = _PID_OFFSET_CTXT if msg_type == MSG_CTXT else _PID_OFFSET_DEFAULT
    if not isinstance(payload, (bytes, bytearray)) or len(payload) < offset + 4:
        return None
    (pid,) = struct.unpack_from("<i", payload, offset)
    return pid if pid > 0 else None


def _pid_start_time(pid: Optional[int]) -> Optional[int]:
    """Return the process start time. Return _EXITED if exited, or None if it cannot be determined."""
    if not pid:
        return None
    try:
        # comm may contain spaces and parentheses. After the last ')', fields start at 3; starttime is field 22.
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
    """Record the process start time on first sight of a PID; regular polls only refresh the timestamp."""
    known = state["known"]
    _, prev_pid, started = known.get(src, (None, None, None))
    if pid and not prev_pid:
        started = _pid_start_time(pid)
        if started == _EXITED:
            return
    if state.get("enabled") and src not in known:
        # When started before training, an exited client may be replaced until the first successful delivery.
        waiting = state["early_start"] and not state["delivered"]
        armed = state["armed"]
        if waiting or not armed.isdisjoint(_active_clients(state)):
            armed.add(src)
    known[src] = (time.monotonic(), prev_pid or pid, started)


def _active_clients(state: Dict[str, Optional[object]]) -> Set[str]:
    """Remove clients that exited, whose PID was reused, or that exceeded the message TTL."""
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
        if status == 1:
            self.writers.setdefault(key, _pid_start_time(pid))
            self.idle.discard(key)
        elif status == 0:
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


def _ctrl_ack(doc: Dict[str, Optional[object]], state: Dict[str, Optional[object]]) -> str:
    """Start ack distinguishes waiting for registration from having active clients."""
    if "stop_status" in doc or "stop_id" in doc:
        collection = state.get("collection")
        pending = collection.pending(state["delivered"]) if collection else set()
        if pending:
            # Bound the control reply even for a large local worker pool.
            pids = sorted(pid for _, pid in pending)
            detail = ", ".join(f"pid={pid}" for pid in pids[:32])
            if len(pids) > 32:
                detail += f", and {len(pids) - 32} more"
            return f"ok pending={len(pids)} {detail}"
        # Do not release the current collection until the CLI has a terminal processor result.
        if "stop_status" in doc and doc.get("complete"):
            state.pop("stop_id")
        return "ok pending=0"
    if doc.get("enabled"):
        count = len(state["armed"])
        return f"ok armed={count}" if count else "ok waiting"
    return "ok"


def apply_ctrl(state: Dict[str, Optional[object]], doc) -> bool:
    """Apply a control message from the CLI to the in-memory state; return whether it took effect."""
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
        # stop: keep the stop_reply delivered at start so ranks receive the complete stop config.
        # The stop config is delivered to every client, including late ranks. Without a stop_reply,
        # reply must be cleared unconditionally and armed emptied; otherwise the stale start config
        # would be delivered again after stop (enabled=False skips the armed check), restarting collection.
        state["reply"] = state.get("stop_reply")
        state["armed"] = set()
    state["group_reply"] = ""
    state["group_delivered"] = set()
    state["enabled"] = bool(doc.get("enabled"))
    # After a config switch, all ranks must fetch it again
    state.setdefault("delivered", set()).clear()
    return True


def _pending_reply(state: Dict[str, Optional[object]], src: str) -> Tuple[str, Optional[Set[str]]]:
    """The reply for this client's current poll; empty text means no reply, and a None set means no dedup marking.

    When collection is enabled, only clients in the current training round receive it.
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

    # Use escaping instead of raising when the log file encoding cannot hold Chinese, so paths in
    # log lines do not make the child process exit. The two entry points intentionally keep the
    # same logging initialization boilerplate; suppress duplicate-code.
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
                # Log the received command on one line so troubleshooting "did the command arrive and
                # what does it contain" only needs this line; map enabled to a readable command name
                # and keep reply quoted so it is distinguishable from surrounding fields.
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
            # Only registration and config polls can join this round; status reports only refresh known clients.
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
