#!/usr/bin/env bash
# Copyright (c) 2026 Huawei Technologies Co.,Ltd.
# MindStudio is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

set -euo pipefail
# 自定义容器名：NAME=my-center bash start_auth.sh CENTER_IP CENTER_IMAGE
# 首次创建多个租户：TENANT_IDS=10,20 bash start_auth.sh CENTER_IP CENTER_IMAGE
# 新增租户：NAME=my-center bash start_auth.sh add-tenant 20 team-b
NAME=${NAME:-msmonitor-center}
STATE="$HOME/$NAME"
umask 077

prepare_credentials() {
  python3 - "$STATE" "$@" <<'PY'
import fcntl
import json
import os
import re
import secrets
import shutil
import sys
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

root, action, ids, requested_scope, origin = sys.argv[1:]
state = Path(root)
config = state / "config" / "center.json"
tenants = ids.split(",") if action == "batch" else [ids]
if len(tenants) != len(set(tenants)):
    raise SystemExit("TENANT_IDS 中的租户编号不能重复")
if any(not re.fullmatch(r"0|[1-9][0-9]{0,9}", t) or int(t) > 2**32 - 1 for t in tenants):
    raise SystemExit("租户编号应为 0 到 4294967295 的整数，不含前导零")
if (requested_scope or action == "add") and not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", requested_scope):
    raise SystemExit("控制范围名称格式无效")


# 脚本可单独复制到宿主机，校验规则与 control/center_config.py 保持一致。
def validate(cfg):
    allowed = {"tenants", "i8_tokens", "scope_accounts", "public_write_origin", "retention_period", "cluster"}
    if not isinstance(cfg, dict) or cfg.keys() - allowed:
        raise SystemExit("center.json 应为 JSON 对象，且仅包含中心支持的字段")
    for key in ("tenants", "i8_tokens"):
        if not isinstance(cfg.get(key), dict) or not cfg[key]:
            raise SystemExit(f"{key} 必须是非空对象")
    seen = {}

    def check(token, field):
        if not isinstance(token, str) or token.startswith("REPLACE_") or not re.fullmatch(r"[A-Za-z0-9._~+/=-]{32,256}", token):
            raise SystemExit(f"Token 格式无效：{field}")
        if token in seen:
            raise SystemExit(f"Token 重复：{seen[token]} 与 {field}，请检查 center.json")
        seen[token] = field

    for account, roles in cfg["tenants"].items():
        if not re.fullmatch(r"0|[1-9][0-9]{0,9}", account) or int(account) > 2**32 - 1:
            raise SystemExit(f"tenants.{account} 租户编号无效")
        if not isinstance(roles, dict) or roles.keys() != {"write_token", "read_token"}:
            raise SystemExit(f"tenants.{account} 必须且只能包含 write_token 和 read_token")
        for role, token in roles.items():
            check(token, f"tenants.{account}.{role}")
    for scope, values in cfg["i8_tokens"].items():
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", scope):
            raise SystemExit("i8_tokens 中的控制范围名称无效")
        if isinstance(values, list):
            if not 1 <= len(values) <= 2:
                raise SystemExit(f"i8_tokens.{scope} 必须包含一个或两个 Token")
            for index, token in enumerate(values):
                check(token, f"i8_tokens.{scope}[{index}]")
        else:
            check(values, f"i8_tokens.{scope}")
    bindings = cfg.get("scope_accounts", {})
    if not isinstance(bindings, dict):
        raise SystemExit("scope_accounts 必须是对象")
    for scope, account in bindings.items():
        if scope not in cfg["i8_tokens"] or not isinstance(account, str) or account not in cfg["tenants"]:
            raise SystemExit(f"scope_accounts.{scope} 的控制范围或租户无效")
    if bindings or "public_write_origin" in cfg:
        address = cfg.get("public_write_origin")
        try:
            url = urlsplit(address if isinstance(address, str) else "")
            if (url.scheme != "https" or not url.hostname or url.port == 0 or url.username is not None
                    or url.path not in ("", "/") or url.query or url.fragment):
                raise ValueError
        except ValueError:
            raise SystemExit("public_write_origin 必须是有效的 HTTPS 中心地址")
    period = cfg.get("retention_period", "30d")
    if not isinstance(period, str) or not re.fullmatch(r"[1-9][0-9]{0,4}[dwy]", period):
        raise SystemExit("retention_period 格式无效")


# 锁定同一中心的配置更新，避免并发新增时覆盖其他租户。
lock = (state / ".config.lock").open("a")
fcntl.flock(lock, fcntl.LOCK_EX)
if config.exists():
    if action == "batch":
        raise SystemExit("已有 center.json，请用 add-tenant 新增租户，或用 TENANT_ID 复用已有租户")
    try:
        cfg = json.loads(config.read_text(encoding="utf-8"))
    except ValueError:
        raise SystemExit("center.json 不是有效的 UTF-8 JSON 文件")
    validate(cfg)
elif action == "add":
    raise SystemExit("未找到 center.json，请核对 NAME 和启动用户")
else:
    cfg = {"tenants": {}, "i8_tokens": {}, "scope_accounts": {}, "public_write_origin": origin}

if origin and cfg.get("public_write_origin", origin).rstrip("/") != origin:
    raise SystemExit("已有 center.json 中的 public_write_origin 与本次地址不一致，请核对配置目录和地址")
mapping = cfg.setdefault("scope_accounts", {})
create = action == "add" or not config.exists()
stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")


def prepare_tenant(tenant, scope):
    if create:
        scope = scope or "demo-job"
        if tenant in cfg["tenants"] or scope in cfg["i8_tokens"] or scope in mapping:
            raise SystemExit("租户编号或控制范围已存在，请使用新的编号和名称")
        if not cfg.get("public_write_origin"):
            raise SystemExit("请先在 center.json 中配置 public_write_origin")
        cfg["tenants"][tenant] = {role: secrets.token_hex(32) for role in ("write_token", "read_token")}
        cfg["i8_tokens"][scope] = secrets.token_hex(32)
        mapping[scope] = tenant

    if tenant not in cfg["tenants"]:
        raise SystemExit("TENANT_ID 未在 center.json 中配置")
    if not scope:
        candidates = [name for name, account in mapping.items() if account == tenant]
        if len(candidates) != 1:
            raise SystemExit("当前租户没有唯一的控制范围，请通过 CONTROL_SCOPE 指定")
        scope = candidates[0]
    if scope not in cfg["i8_tokens"] or mapping.get(scope, tenant) != tenant:
        raise SystemExit("CONTROL_SCOPE 未配置，或绑定了其他租户")
    control = cfg["i8_tokens"][scope]
    if isinstance(control, list):
        control = control[-1]  # 与共享接入一致，轮换顺序为 [旧, 新]。
    tenant_tokens = cfg["tenants"][tenant]
    return {"write": tenant_tokens["write_token"], "read": tenant_tokens["read_token"], "control": control}


credentials = {}
for tenant in tenants:
    credentials[tenant] = prepare_tenant(tenant, f"tenant-{tenant}" if action == "batch" else requested_scope)

# 所有租户（含轮换中的旧控制凭据）通过检查后再写文件。
if create:
    validate(cfg)
outputs = {}
with ExitStack() as rollback:
    for tenant, tokens in credentials.items():
        out = state / f"client-credentials.{tenant}.{stamp}"
        out.mkdir(mode=0o700)
        rollback.callback(shutil.rmtree, out)
        for role, token in tokens.items():
            (out / f"{role}.token").write_text(token + "\n", encoding="utf-8")
        outputs[tenant] = out

    if create:
        if action == "add":
            backup_path = state / f"center.json.{stamp}.bak"
            with backup_path.open("xb") as backup:
                rollback.callback(backup_path.unlink)
                backup.write(config.read_bytes())
        pending = state / f".center.json.{stamp}"
        with pending.open("x", encoding="utf-8") as f:
            rollback.callback(pending.unlink)
            json.dump(cfg, f, indent=2)
            if action == "add":
                os.fchown(f.fileno(), -1, config.stat().st_gid)
                os.fchmod(f.fileno(), 0o640)
        pending.replace(config)
    rollback.pop_all()

if action == "add":
    print(f"原配置备份：{backup_path}", file=sys.stderr)
for tenant, out in outputs.items():
    print(f"租户 {tenant} 的凭据目录：{out}")
PY
}

if [ "${1:-}" = add-tenant ]; then
  [ "$#" -eq 3 ] || { echo "用法：bash start_auth.sh add-tenant TENANT_ID CONTROL_SCOPE"; exit 1; }
  [ -f "$STATE/config/center.json" ] && [ ! -e "$STATE/config/enrollment" ] || {
    echo "请核对 NAME 和启动用户，仅支持未使用共享目录的鉴权中心"
    exit 1
  }
  prepare_credentials add "$2" "$3" ""
  printf '重启后生效：docker restart %s\n' "$NAME"
  exit 0
fi

CENTER_IP=${1:?Usage: bash start_auth.sh CENTER_IP CENTER_IMAGE [SHARED_DIRECTORY]}
CENTER_IMAGE=${2:?Missing center image}
SHARED=${3:-}
CENTER_PORT=${CENTER_PORT:-8443}
GRAFANA_PORT=${GRAFANA_PORT:-3000}
action=start
if [ -n "${TENANT_IDS+x}" ]; then
  if [ -n "$SHARED" ] || [ -n "${TENANT_ID:-}" ] || [ -n "${CONTROL_SCOPE:-}" ]; then
    echo "TENANT_IDS 不能与共享目录、TENANT_ID 或 CONTROL_SCOPE 同时使用"
    exit 1
  fi
  action=batch
  TENANT_ID=${TENANT_IDS%%,*}
else
  TENANT_ID=${TENANT_ID:-10}
fi
ORIGIN="https://${CENTER_HOST:-$CENTER_IP}:$CENTER_PORT"
WRITE_URL="$ORIGIN/insert/$TENANT_ID/prometheus/api/v1/write"
printf '即将启动 %s，中心入口 %s，Grafana http://127.0.0.1:%s\n' "$NAME" "$ORIGIN" "$GRAFANA_PORT"
install -d -m 0700 "$STATE"
install -d -m 0755 "$STATE/config"
if [ ! -e "$STATE/config/tls.pem" ]; then
  for file in "$STATE/test-server.key" "$STATE/config/ca.pem"; do
    [ ! -e "$file" ] || { echo "请先核对已有证书文件 $file"; exit 1; }
  done
  openssl req -x509 -newkey rsa:2048 -nodes -days 7 \
    -subj "/CN=$CENTER_IP" -addext "subjectAltName=IP:$CENTER_IP" \
    -keyout "$STATE/test-server.key" -out "$STATE/config/ca.pem"
  cat "$STATE/config/ca.pem" "$STATE/test-server.key" > "$STATE/config/tls.pem"
fi
if [ ! -e "$STATE/config/grafana-admin-password" ]; then
  openssl rand -hex 24 > "$STATE/config/grafana-admin-password"
fi
group=$(id -g)
chgrp "$group" "$STATE/config/"{tls.pem,grafana-admin-password}
chmod 0640 "$STATE/config/"{tls.pem,grafana-admin-password}
if [ -s "$STATE/config/ca.pem" ]; then
  chmod 0644 "$STATE/config/ca.pem"
fi
access=(--group-add "$group")
args=(--enable-auth)
if [ -n "$SHARED" ]; then
  [[ "$SHARED" = /* && -d "$SHARED" ]] || { echo '请填写已有共享目录的绝对路径'; exit 1; }
  mkdir -p "$STATE/config/enrollment"
  access+=(--group-add "$(stat -c %g "$SHARED")" --mount "type=bind,src=$SHARED,dst=/etc/msmonitor/enrollment")
  args+=(--remote-write-url "$WRITE_URL")
  creds="凭据目录：$SHARED"
else
  [ ! -e "$STATE/config/enrollment" ] || { echo "该配置目录用于共享接入，请输入原共享路径或为新中心另选 NAME"; exit 1; }
  creds=$(prepare_credentials "$action" "${TENANT_IDS-$TENANT_ID}" "${CONTROL_SCOPE:-}" "$ORIGIN")
  access+=(-e MSMONITOR_GRAFANA_TENANT="$TENANT_ID")
fi
if [ -e "$STATE/config/center.json" ]; then
  chgrp "$group" "$STATE/config/center.json"
  chmod 0640 "$STATE/config/center.json"
fi
printf '%s\nGrafana 密码文件：%s\n' "$creds" "$STATE/config/grafana-admin-password"
docker run -d --name "$NAME" --restart unless-stopped --stop-timeout 45 \
  -e "MSMONITOR_GRAFANA_PUBLIC_ORIGIN=http://127.0.0.1:$GRAFANA_PORT" \
  -p "$CENTER_IP:$CENTER_PORT:8443" -p "127.0.0.1:$GRAFANA_PORT:3000" \
  --mount "type=bind,src=$STATE/config,dst=/etc/msmonitor,readonly" \
  --mount "type=volume,src=$NAME-data,dst=/data" \
  "${access[@]}" "$CENTER_IMAGE" "${args[@]}" || {
  status=$?
  if [ "$action" = batch ]; then
    echo "配置和凭据已保存。排除 Docker 故障后，将 TENANT_IDS 替换为 TENANT_ID=$TENANT_ID 重试。" >&2
  fi
  exit "$status"
}
