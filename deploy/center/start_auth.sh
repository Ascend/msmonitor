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
CENTER_IP=${1:?Usage: bash start_auth.sh CENTER_IP CENTER_IMAGE [SHARED_DIRECTORY]}
CENTER_IMAGE=${2:?Missing center image}
SHARED=${3:-}
NAME=${NAME:-msmonitor-center}
CENTER_PORT=${CENTER_PORT:-8443}
GRAFANA_PORT=${GRAFANA_PORT:-3000}
STATE="$HOME/$NAME"
TENANT_ID=${TENANT_ID:-10}
ORIGIN="https://${CENTER_HOST:-$CENTER_IP}:$CENTER_PORT"
WRITE_URL="$ORIGIN/insert/$TENANT_ID/prometheus/api/v1/write"
umask 077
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
  creds=$SHARED
else
  [ ! -e "$STATE/config/enrollment" ] || { echo "该配置目录用于共享接入，请输入原共享路径或为新中心另选 NAME"; exit 1; }
  creds=$(mktemp -d "$STATE/client-credentials.XXXXXX")
  python3 - "$STATE/config/center.json" "$TENANT_ID" "$ORIGIN" "$creds" "${CONTROL_SCOPE:-}" <<'PY'
import json, re, secrets, sys
from pathlib import Path

path, tenant, origin, out, scope = sys.argv[1:]
config = Path(path)
if scope and not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", scope):
    raise SystemExit("CONTROL_SCOPE 格式无效")
if not config.exists():
    scope = scope or "demo-job"
    data = {
        "tenants": {tenant: {role: secrets.token_hex(32) for role in ("write_token", "read_token")}},
        "i8_tokens": {scope: secrets.token_hex(32)},
        "scope_accounts": {scope: tenant},
        "public_write_origin": origin,
    }
    with config.open("x", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
cfg = json.loads(config.read_text(encoding="utf-8"))
if cfg.get("public_write_origin", origin).rstrip("/") != origin:
    raise SystemExit("已有 center.json 中的 public_write_origin 与本次地址不一致，请核对配置目录和地址")
if tenant not in cfg["tenants"]:
    raise SystemExit("TENANT_ID 未在 center.json 中配置")
scope_accounts = cfg.get("scope_accounts", {})
if not scope:
    candidates = [name for name, account in scope_accounts.items() if account == tenant]
    if len(candidates) != 1:
        raise SystemExit("当前租户没有唯一的控制范围，请通过 CONTROL_SCOPE 指定")
    scope = candidates[0]
if scope not in cfg["i8_tokens"] or scope_accounts.get(scope, tenant) != tenant:
    raise SystemExit("CONTROL_SCOPE 未配置，或绑定了其他租户")
control = cfg["i8_tokens"][scope]
if isinstance(control, list):
    if not 1 <= len(control) <= 2:
        raise SystemExit("控制 Token 列表必须包含一个或两个 Token")
    control = control[-1]  # 与共享接入一致，轮换顺序为 [旧, 新]。
tenant_tokens = cfg["tenants"][tenant]
tokens = {"write": tenant_tokens["write_token"], "read": tenant_tokens["read_token"], "control": control}
for role, token in tokens.items():
    if not isinstance(token, str) or token.startswith("REPLACE_"):
        raise SystemExit(f"请核对 {role} 凭据")
for role, token in tokens.items():
    (Path(out) / f"{role}.token").write_text(token + "\n", encoding="utf-8")
PY
  access+=(-e MSMONITOR_GRAFANA_TENANT="$TENANT_ID")
fi
if [ -e "$STATE/config/center.json" ]; then
  chgrp "$group" "$STATE/config/center.json"
  chmod 0640 "$STATE/config/center.json"
fi
docker run -d --name "$NAME" --restart unless-stopped --stop-timeout 45 \
  -e "MSMONITOR_GRAFANA_PUBLIC_ORIGIN=http://127.0.0.1:$GRAFANA_PORT" \
  -p "$CENTER_IP:$CENTER_PORT:8443" -p "127.0.0.1:$GRAFANA_PORT:3000" \
  --mount "type=bind,src=$STATE/config,dst=/etc/msmonitor,readonly" \
  --mount "type=volume,src=$NAME-data,dst=/data" \
  "${access[@]}" "$CENTER_IMAGE" "${args[@]}"
printf '凭据目录：%s\nGrafana 密码文件：%s\n' "$creds" "$STATE/config/grafana-admin-password"
