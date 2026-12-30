# 部署 msMonitor 指标监控中心

监控中心（beta）接收训练节点上报的指标，供用户在 Grafana 中查看。仅在训练节点导出本地 Trace 时，可跳过中心部署。

## 选择部署方式

**按使用环境选择表中一行即可。** 已部署中心、只需增加租户时，直接查看[新增租户](#新增租户)。

| 使用环境 | 部署步骤 |
| --- | --- |
| 使用 Docker 部署中心，供单个训练作业专用，只有受信任的客户端能访问中心。 | [获取镜像](#获取监控中心镜像)，为该作业[启动一个中心容器](#启动中心容器)。训练节点上报和客户端查询均免 Token 鉴权。 |
| 使用 Docker 部署中心，供多个训练作业或团队**同时**使用，需要分别管理上报和查询权限。 | [获取镜像](#获取监控中心镜像)，[启动共享中心](#启动多租户鉴权中心)。管理员按租户分发写入或查询凭据（Token）。 |
| 在 Kubernetes 集群中使用现成镜像部署一个带看板的中心。 | [部署单实例中心](#kubernetes-单实例中心)。 |
| 在 Kubernetes 集群中只需接收、保存和查询训练指标。 | [部署指标读写服务](#kubernetes-独立部署指标读写服务)，可省去节点控制服务和 PostgreSQL。 |

## 中心架构

下图展示使用 Docker 部署的监控中心。训练节点上报指标，用户通过 Grafana 查询 VictoriaMetrics 中的作业数据。

![msMonitor 指标监控中心的指标与控制链路](../figures/msmonitor_metric_center.png)

## 获取监控中心镜像

**拉取镜像和源码构建二选一。** 已有镜像可跳过本节。Docker 和 Kubernetes 单实例部署使用同一个镜像。

查看[下载渠道及历史标签](../../../docker/supported_tags.md)，或参阅 Ubuntu 和 openEuler 镜像的构建与运行指南（[中文](../../../docker/center/OVERVIEW.zh.md) / [English](../../../docker/center/OVERVIEW.md)）。

**从发布地址拉取**

```bash
CENTER_IMAGE='swr.cn-north-4.myhuaweicloud.com/mindstudio-image/msmonitor-center:master-87d7650056df'
docker pull "$CENTER_IMAGE"
```

镜像版本会持续更新。可登录 [华为云 SWR 控制台](https://console.huaweicloud.com/swr/)，选择“华北-北京四”，在镜像中心搜索 `msmonitor-center`，确认所属组织为 `mindstudio-image`，进入详情查看版本标签和拉取命令，再更新上面的 `CENTER_IMAGE`。

**从源码构建**

在仓库根目录执行：

```bash
CENTER_IMAGE=msmonitor-center:beta
docker build -t "$CENTER_IMAGE" deploy/center
```

默认构建包含 Grafana 和看板的完整镜像。通过 `--target` 可选择构建内容：

| Target | 镜像内容 |
| --- | --- |
| `visualization`（默认） | 中心服务、Grafana 和看板 |
| `center` | 中心服务，包含时序存储和节点控制服务 |
| `i8-service` | 节点注册与控制服务，供 Kubernetes 等独立部署使用 |

仅需中心服务、不需要 Grafana 时，用下面的命令替代上面的构建命令：

```bash
docker build --target center -t msmonitor-center:base deploy/center
```

## Docker 部署

**两种启动方式任选其一。** 单作业免鉴权使用下方命令。需要 Token 鉴权时，跳到[启动多租户鉴权中心](#启动多租户鉴权中心)，跳过本节的免鉴权命令。

### 启动中心容器

**免鉴权部署。** 在中心服务器上执行。将 `CENTER_IP` 换成训练节点能访问的中心服务器网卡 IP。Docker 用它绑定上报端口，中心用它生成训练侧写入地址。多网卡服务器可用 `ip -br addr` 查看本机地址。

- `CENTER_PORT` 为宿主机上报端口，映射到容器的 `8443`，训练节点通过 `CENTER_IP:CENTER_PORT` 上报数据。
- `GRAFANA_PORT` 为宿主机可视化端口，映射到容器的 `3000`。示例将它绑定在中心服务器的 `127.0.0.1`，从个人电脑访问时，需要先通过 [SSH 转发](#从个人电脑访问看板)到本地。

```bash
# 收到镜像归档时，先取消注释并替换文件名和加载后的镜像标签；已 pull 或 build 时沿用 CENTER_IMAGE。
# docker load -i msmonitor-center.tar.gz
# CENTER_IMAGE=msmonitor-center:beta
CENTER_IP=192.0.2.10
NAME=msmonitor-center
CENTER_PORT=8443  # 上报端口，供训练节点连接
GRAFANA_PORT=3000  # Grafana 可视化端口，供浏览器访问

docker run -d --name "$NAME" \
  -p "$CENTER_IP:$CENTER_PORT:8443" -p "127.0.0.1:$GRAFANA_PORT:3000" \
  -e "MSMONITOR_GRAFANA_PUBLIC_ORIGIN=http://127.0.0.1:$GRAFANA_PORT" \
  -v "$NAME-data:/data" "$CENTER_IMAGE" --remote-write-url "http://$CENTER_IP:$CENTER_PORT"
```

**查看连接地址。** 在中心服务器执行：

```bash
docker logs -f "$NAME"
```

本次启动出现 `Center ready` 后，从 `Training (...)` 行复制 `--remote-write-url` 参数给训练节点，从 `Grafana` 行查看看板地址。按 Ctrl+C 退出日志查看，容器会继续运行。要核对宿主机端口映射，可执行 `docker port "$NAME"`。免鉴权部署使用新数据卷时，Grafana 首次登录账号和密码均为 `admin`。

默认密码无法登录？请参见[重置 Grafana 管理员密码](#重置-grafana-管理员密码)。

- [训练侧启动示例](#训练侧启动示例)
- [从个人电脑访问看板](#从个人电脑访问看板)

#### 训练侧启动示例

在训练节点执行，将示例地址替换为中心日志中 `Training (...)` 行显示的地址。

```bash
msmonitor start --output-dir /data/msmonitor --job-id job-1 --remote-write-url http://192.0.2.10:8443
```

#### 从个人电脑访问看板

**可选。** 仅需从个人电脑查看 Grafana 时，在个人电脑执行以下命令，将用户名和服务器地址换为实际值。命令将个人电脑的 `3000` 端口转发到中心服务器的 `127.0.0.1:3000`（Grafana 端口）。保持 SSH 连接，在浏览器打开 <http://127.0.0.1:3000>。如果部署时修改了 `GRAFANA_PORT`，将命令中第二个 `3000` 换为该值。

```bash
ssh -N -L 3000:127.0.0.1:3000 用户名@中心服务器IP
```

### 启动多租户鉴权中心

多个训练作业或团队同时使用一个中心时，管理员按租户分发写入和查询 Token。这样，各团队可以使用同一地址上报指标，中心只允许凭据持有者访问授权租户的数据。下图以写入为例：训练节点先用受信任的 CA 验证中心证书，再通过 HTTPS 发送本租户的写入 Token。

![共享中心按租户验证指标写入权限](../figures/msmonitor_tenant_auth.png)

**首次启动。** 手动拷贝上传脚本到服务器，把下面的 IP 换成训练节点可访问的中心服务器地址，镜像名换成本机已有的标签：

<details>
<summary>展开查看并复制 start_auth.sh</summary>

```bash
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
```

</details>

在中心服务器上进入脚本所在目录。测试部署可直接启动，正式部署请先[配置已有证书](#证书配置)。若使用租户专用共享目录自动分发凭据，请直接按[共享目录接入](#使用共享目录自动接入可选)操作，跳过下面的启动命令。

**首次启动只执行以下一条命令。** 默认容器名为 `msmonitor-center`。如需更名，在所选命令前加 `NAME=my-center`，后续执行脚本时也加上该设置，Docker 命令中的容器名相应改为 `my-center`。

查询服务根据可用 CPU 和内存自动确定聚合进程数上限。

- **只创建租户 10**

  ```bash
  bash start_auth.sh 192.0.2.10 msmonitor-center:beta
  ```

- **同时创建租户 10 和 20**

  ```bash
  TENANT_IDS=10,20 bash start_auth.sh 192.0.2.10 msmonitor-center:beta
  ```

  脚本只启动一个容器，为每个租户生成独立凭据。日志中的 `Training (tenant-10)` 和 `Training (tenant-20)` 分别给出租户 `10` 和 `20` 的写入地址。内置 Grafana 显示第一个租户的数据。`TENANT_IDS` 仅用于首次创建配置，不能与共享目录、`TENANT_ID` 或 `CONTROL_SCOPE` 同时使用。

#### 确认中心启动成功

首次启动或重启后，在中心服务器上执行：

```bash
docker ps -a --filter name=msmonitor-center
docker logs --tail 50 msmonitor-center
```

查看 `STATUS` 列。显示 `Up ... (healthy)` 表示健康检查通过。`health: starting` 表示仍在启动，稍后再查。如果没有显示健康状态，请确认本次启动日志中出现 `Center ready on container port 8443`，且容器持续运行。若反复重启，请查看[常见问题](#常见问题)。

从本次启动的 `Training (...)` 行获取各租户的写入地址，按[训练侧接入](#训练侧接入)启动上报。已使用共享目录的用户请继续按[共享目录接入](#使用共享目录自动接入可选)挂载凭据。

#### 训练侧接入

根据写入地址中的租户编号选择凭据目录，例如 `/insert/20/` 对应 `client-credentials.20.<时间戳>/`。将 `write.token` 和 `ca.pem` 复制到训练环境（例如 `/data/msmonitor-auth/`），在训练节点执行。写入 URL 使用中心日志 `Training (...)` 行中的实际地址；使用系统已信任的证书时可省略 `--ca-file`。

```bash
msmonitor start --output-dir /data/msmonitor --job-id job-1 \
  --remote-write-url https://192.0.2.10:8443/insert/10/prometheus/api/v1/write \
  --token-file /data/msmonitor-auth/write.token --ca-file /data/msmonitor-auth/ca.pem
```

凭据也可放在同租户的共享存储中，将上述文件路径改为训练环境中的共享路径即可。

#### 生成的配置与凭据

默认容器名为 `msmonitor-center`，文件生成在中心服务器的 `$HOME/msmonitor-center` 下。凭据目录按租户编号和服务器本地时间命名，精确到微秒，例如 `client-credentials.10.20261218-143025-123456`。实际路径以脚本输出为准。自定义 `NAME` 时，根目录对应为 `$HOME/$NAME`。

| 文件路径 | 用途 |
| --- | --- |
| `client-credentials.<租户编号>.<时间戳>/write.token` | 训练节点上报指标使用的写入 Token |
| `client-credentials.<租户编号>.<时间戳>/read.token` | 查询客户端使用的读取 Token |
| `client-credentials.<租户编号>.<时间戳>/control.token` | 节点注册与心跳使用的控制 Token |
| `config/center.json` | 管理租户编号、读写 Token 和控制凭据；新增租户时由脚本更新 |
| `config/tls.pem` | 中心 HTTPS 证书链和服务器私钥，保留在中心服务器 |
| `config/ca.pem` | 测试证书或私有 CA 的公共证书，供训练节点验证中心身份 |
| `config/grafana-admin-password` | Grafana 初始管理员密码，登录账号为 `admin` |

**控制范围（`CONTROL_SCOPE`）** 用于区分同一中心内不同组节点的注册和心跳。中心根据节点提交的 `control.token` 识别它所属的组。每个组绑定一个租户，同一租户可以有多个组。

复用已有 `center.json` 时，脚本按 `TENANT_ID` 选择租户。该租户只有一个组时，脚本会自动选用。存在多个组时，通过 `CONTROL_SCOPE` 指定组名。控制 Token 按 `[旧, 新]` 轮换时导出新 Token。

内置 Grafana 已配置查询凭据，使用 Grafana 账号和密码登录即可；复用数据卷时沿用原密码。

#### 新增租户

**仅在已有中心需要追加租户时执行。** 目标租户已存在或使用共享目录自动接入时，跳过本节。

使用首次启动中心的账号，进入脚本所在目录。假设已有租户 `10`，执行以下命令新增租户 `20`：

```bash
bash start_auth.sh add-tenant 20 team-b
```

- `20` 是新租户的编号，用于指标写入地址中的 `/insert/20/`。
- `team-b` 是给这组节点取的名字（控制范围名称）。中心通过该组的控制 Token 识别节点的注册和心跳。可以直接用 `team-b`，也可以换成自定义名称，无需提前创建。

租户编号和组名在当前中心内都要唯一。组名可用 1 至 128 个英文字母、数字、点、下划线或短横线。

脚本在 `$HOME/$NAME` 下备份原配置为 `center.json.<时间戳>.bak`，更新 `config/center.json`，并将新租户的三个 Token 保存到新的凭据目录。备份包含所有原有租户的凭据，请留在中心服务器。

<details>
<summary>查看配置示例：team-b 如何关联租户 20（无需手动配置）</summary>

以下是脚本自动写入 `config/center.json` 的部分内容。示例省略了已有租户和其他配置，并用占位符代替实际 Token。

```json
{
  "tenants": {
    "20": {
      "write_token": "<写入 Token>",
      "read_token": "<查询 Token>"
    }
  },
  "i8_tokens": {
    "team-b": "<控制 Token>"
  },
  "scope_accounts": {
    "team-b": "20"
  }
}
```

中心通过 `i8_tokens` 中的控制 Token 识别节点所属的组 `team-b`，再通过 `scope_accounts` 找到对应的租户 `20`。该租户的指标写入和查询分别使用 `tenants` 中的 `write_token` 和 `read_token`。

</details>

**仅在新增成功后重启。** 脚本若提示 Token 重复，请先检查[常见问题](#常见问题)，不要重启。重启会短暂中断所有租户的访问，请在合适的时间执行：

```bash
docker restart msmonitor-center
```

命令回显容器名后，先[确认中心启动成功](#确认中心启动成功)。从本次日志的 `Training (team-b)` 行复制写入地址，配合新目录中的 `write.token` 完成[训练侧接入](#训练侧接入)。如果使用了其他组名，请查找对应的 `Training (<组名>)` 行。内置 Grafana 仍显示首次启动时选定的租户。

#### 证书配置

- **测试部署**。首次启动且未准备 `config/tls.pem` 时，脚本自动生成有效期为 7 天的自签名证书。公共证书为 `config/ca.pem`，私钥为根目录下的 `test-server.key`，合并文件为 `config/tls.pem`。
- **正式部署**。启动前将服务器证书链和私钥合并到 `config/tls.pem`。证书的 SAN 应包含训练侧访问的 IP 或域名；通过域名访问时，用 `CENTER_HOST` 指定该域名。使用私有 CA 时，将 CA 公共证书放到 `config/ca.pem`；客户端系统已信任的 CA 可使用系统信任库。

以下示例仅用于正式部署。首次启动前，将证书链和私钥路径换成实际路径。自定义容器名时，将目录中的 `msmonitor-center` 换为对应名称。

```bash
install -d -m 0755 "$HOME/msmonitor-center/config"
(umask 077; set -C; cat /path/to/server-chain.pem /path/to/server.key > "$HOME/msmonitor-center/config/tls.pem")
```

#### 使用共享目录自动接入（可选）

**仅适用于首次启动时选择共享目录的单租户中心。** 以下命令替代前面的普通启动和手动分发凭据流程。

在中心服务器准备租户专用共享目录。目录组应为训练进程所属组，中心容器通过该组写入凭据。可用 `chmod 2770 /path/to/team-share` 赋予目录组写入和进入权限，并让新文件继承目录组。首次启动时传入该目录的绝对路径。

```bash
bash start_auth.sh 192.0.2.10 msmonitor-center:beta /path/to/team-share
```

[确认中心启动成功](#确认中心启动成功)后，检查中心向该目录写入的 `client.json`、`write.token`、`control.token` 及所需的 `ca.pem`。在各训练容器的 `docker run` 命令中添加以下挂载参数，源路径使用训练宿主机上的实际共享路径：

```bash
-v /path/to/team-share:/etc/msmonitor/enrollment:ro
```

随后在训练容器内执行，CLI 自动读取完整写入地址、Token 和 CA：

```bash
msmonitor start --output-dir /data/msmonitor --job-id job-1 \
  --remote-write-url https://192.0.2.10:8443
```

同一训练作业的所有节点使用相同的 `--job-id`。

## Kubernetes 部署

按需选择单实例中心或独立指标读写服务，两种方式无需连续部署。

### Kubernetes 单实例中心

如果训练环境已由 Kubernetes 管理，可以在同一个集群部署一个带 Grafana 的 msMonitor 中心。此示例用于受信任的内网，训练侧使用 HTTP 上报。中心运行一个 Pod，集群有一个能运行该 Pod 的工作节点即可。Kubernetes 用 Service 提供固定访问地址，用持久卷保存指标和看板数据。

1. **连接集群。** 从平台控制台获取 kubeconfig，或由集群管理员提供。它是 `kubectl` 连接集群的配置文件。下面的命令在有 `kubectl` 的电脑上执行。命名空间用于组织部署资源，示例使用 `msmonitor-system`。如果平台已分配命名空间，使用分配的名称。

   ```bash
   export KUBECONFIG=/path/to/kubeconfig
   kubectl cluster-info
   # 仅在命名空间不存在时执行
   kubectl create namespace msmonitor-system
   ```

2. **部署镜像。** 从仓库根目录打开下方 YAML。按需修改 `image` 和存储容量。集群有默认 StorageClass 时会自动申请磁盘，否则填写平台提供的 `storageClassName`。如果使用自定义命名空间，同时修改 YAML 的 `--remote-write-url` 中的命名空间。镜像仓库需要认证时，在工作负载中配置平台提供的 `imagePullSecrets`。 [单实例 YAML](../../../deploy/center/k8s-standalone.yaml)

   ```bash
   kubectl -n msmonitor-system apply -f deploy/center/k8s-standalone.yaml
   kubectl -n msmonitor-system rollout status deployment/msmonitor-center
   kubectl -n msmonitor-system get pods,pvc,svc
   ```

完成上述两步后，中心已部署。以下操作按需独立执行。

- **接入训练节点时，启动上报。** 在同一 Kubernetes 集群的训练环境内执行。这个地址由 Service 名和命名空间组成，中心 Pod 重建后仍可使用。

   ```bash
   msmonitor start --output-dir /data/msmonitor --job-id job-1 \
     --remote-write-url http://msmonitor-center.msmonitor-system:8443
   ```

   训练机在集群外时，请平台为上报端口 `8443` 提供训练网络可达的内网入口，例如内网负载均衡。将 YAML 和训练命令中的 `--remote-write-url` 换为该入口的实际地址及端口。 [Kubernetes Service](https://kubernetes.io/docs/concepts/services-networking/service/)

- **需要查看看板时，打开 Grafana。** 在个人电脑执行端口转发并保持终端打开，在浏览器访问 `http://127.0.0.1:3000`。新数据卷首次登录的账号和密码均为 `admin`。

   ```bash
   kubectl -n msmonitor-system port-forward service/msmonitor-center 3000:3000
   ```

### Kubernetes 独立部署指标读写服务

供平台管理员单独部署指标接收、存储和查询服务。准备好 Kubernetes 集群、VictoriaMetrics Operator、持久存储和 HTTPS 入口后，配置租户 Token 并部署 `deploy/center/metrics/` 下的清单。

详细配置、部署命令和运维验证见[指标读写服务部署与运维](../development_guide/msmonitor_metrics_deployment.md)。

## 常见问题

以下示例使用默认容器名。自定义容器名时，请将 `msmonitor-center` 替换为实际名称。

Docker 中心可用 `docker stop -t 45 msmonitor-center` 停止，用 `docker start msmonitor-center` 恢复。更换镜像时先停止并重命名旧容器，再用原容器名、原数据卷及原凭据启动新容器。

| 现象 | 处理方式 |
| --- | --- |
| 脚本提示 `Token 重复`，或容器反复重启并报 `Use distinct tokens for each tenant, permission and I8 scope` | 检查 `config/center.json` 中各租户的读写 Token 和 `i8_tokens` 中的所有控制 Token（含轮换值）。每项必须唯一。脚本会指出重复字段，并在写入配置和导出凭据前停止。修正冲突并同步对应凭据后，再重试原操作。 |
| 首次批量启动时 `docker run` 失败，但已生成 `center.json` | 保留配置和各租户凭据。排除镜像、端口或同名容器问题后，将原命令的 `TENANT_IDS` 换成 `TENANT_ID=<列表中第一个编号>`。例如原来使用 `TENANT_IDS=20,10`，重试用 `TENANT_ID=20 bash start_auth.sh 192.0.2.10 msmonitor-center:beta`。这样 Grafana 仍展示租户 20，脚本只重新导出该租户的已有凭据，其他租户继续使用原目录。 |
| 容器名已占用 | 用 `docker ps -a` 找原容器。继续使用已停止的中心可执行 `docker start 容器名`。另起实例时，回到[Docker 部署](#docker-部署)修改 `NAME`，卷名和配置目录会随之更改。 |
| Docker 提示端口已被占用 | 对照报错里的宿主机 IP 和端口。中心入口改 `CENTER_PORT`，Grafana 改 `GRAFANA_PORT`。首次部署在[Docker 部署](#docker-部署)中修改端口。 |
| 独占启动也提示 `Authenticated center requires /etc/msmonitor/tls.pem` | 检查是否挂载了鉴权配置、共享目录或以前用于鉴权的卷。鉴权卷重启时须挂回原证书和配置；测独占模式可换新卷。 |
| 证书校验失败 | 使用证书覆盖的 IP 或域名。测试或私有 CA 的客户端需信任相应公共证书；测试证书有效期为 7 天。 |
| 注册返回 401 | 检查 daemon 使用的 `control.token`；指标上报使用同一租户的 `write.token`。 |
| 从训练节点连不上，但宿主机自测成功 | 在训练节点核对中心 IP 和宿主机发布端口。鉴权部署同时核对 HTTPS 地址、CA 和对应租户的写入 Token。 |

### 重置 Grafana 管理员密码

免鉴权部署复用数据卷时，Grafana 会保留原密码。如果忘记密码，请在**中心服务器宿主机**的 Bash 终端执行以下命令。若容器名有变，请将 `msmonitor-center` 替换为实际容器名。

```bash
read -rsp '输入新的 Grafana 密码: ' grafana_password
printf '\n'
docker exec msmonitor-center /usr/share/grafana/bin/grafana cli \
  --homepath /usr/share/grafana \
  --configOverrides cfg:default.paths.data=/data/grafana \
  admin reset-admin-password "$grafana_password"
unset grafana_password
```

按提示输入新密码并按回车键，输入时不回显。重置成功后，使用 `admin` 和新密码登录 Grafana。

## 容器配置

### Docker 启动参数

在中心服务器上修改[启动命令](#启动中心容器)。免鉴权部署直接使用该命令即可。修改端口、挂载目录或启动参数后，使用新命令重建容器，保留原数据卷。

| 要设置的内容 | 在哪里改 | 示例或用途 |
| --- | --- | --- |
| 容器名和数据卷 | 命令开头的 `NAME` | 默认容器名为 `msmonitor-center`，指标等数据保存在 Docker 命名卷 `msmonitor-center-data`。 |
| 上报地址和看板端口 | 命令开头的 `CENTER_IP`、`CENTER_PORT`、`GRAFANA_PORT` | `CENTER_IP` 填训练节点可达的宿主机 IP。默认上报端口为 `8443`，看板端口为 `3000`。 |
| 训练侧写入地址 | 镜像名后的 `--remote-write-url` | 独占部署填写中心地址；共享目录接入填写含租户路径的完整 HTTPS 写入 URL。 |
| Token 鉴权 | 镜像名后的 `--enable-auth` | 启动前准备下表中的证书和凭据。[鉴权示例](#启动多租户鉴权中心)中的 `start_auth.sh` 可代为准备并启动中心。 |

### Docker 鉴权配置文件

在**中心服务器宿主机**上准备文件。以默认容器名为例，`docker run` 的 `-v "$HOME/msmonitor-center/config:/etc/msmonitor:ro"` 将下表左侧目录只读挂载到容器内。中心启动时从右侧路径读取配置。

| 宿主机文件 | 容器内路径 | 怎么用 |
| --- | --- | --- |
| `$HOME/msmonitor-center/config/center.json` | `/etc/msmonitor/center.json` | 显式鉴权时由启动脚本生成。编辑 `tenants` 配置租户读写凭据，`i8_tokens` 配置节点控制凭据，`retention_period` 配置指标保留时间（默认 `30d`）。自备此文件用于共享接入时，填写中心地址 `public_write_origin` 和租户绑定 `scope_accounts`。 |
| `$HOME/msmonitor-center/config/tls.pem` | `/etc/msmonitor/tls.pem` | 存放中心 HTTPS 证书链和服务器私钥。使用正式证书时按[证书配置](#证书配置)准备。 |
| `$HOME/msmonitor-center/config/ca.pem` | `/etc/msmonitor/ca.pem` | 使用私有 CA 或测试证书时提供。训练侧用这份公共证书验证中心身份。 |
| `$HOME/msmonitor-center/config/grafana-admin-password` | `/etc/msmonitor/grafana-admin-password` | 启动脚本生成的 Grafana 初始管理员密码文件，首次登录时使用。 |
