#!/usr/bin/env bash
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
  python3 - "$STATE/config/center.json" "$TENANT_ID" "$ORIGIN" "$creds" <<'PY'
import json, secrets, sys
from pathlib import Path

path, tenant, origin, out = sys.argv[1:]
config = Path(path)
if not config.exists():
    data = {
        "tenants": {tenant: {role: secrets.token_hex(32) for role in ("write_token", "read_token")}},
        "i8_tokens": {"demo-job": secrets.token_hex(32)},
        "scope_accounts": {"demo-job": tenant},
        "public_write_origin": origin,
    }
    with config.open("x", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
cfg = json.loads(config.read_text(encoding="utf-8"))
if cfg.get("public_write_origin", origin).rstrip("/") != origin:
    raise SystemExit("已有 center.json 中的 public_write_origin 与本次地址不一致，请核对配置目录和地址")
control = cfg["i8_tokens"]["demo-job"]
tokens = {"write": cfg["tenants"][tenant]["write_token"], "read": cfg["tenants"][tenant]["read_token"], "control": control}
for role, token in tokens.items():
    if not isinstance(token, str) or token.startswith("REPLACE_"):
        raise SystemExit(f"请核对 {role} 凭据；此首次部署示例使用一个有效 Token")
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
