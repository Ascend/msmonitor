# 部署 msMonitor 中心（beta）

| 我的场景 | 从这里开始 |
| --- | --- |
| 一个团队独占内网，已有中心和 Grafana 统一镜像 | [单 Docker 快速开始](#单-docker-团队独占部署) |
| 训练节点需要鉴权，或多个团队需要隔离 | [单 Docker 鉴权部署](#单-docker-鉴权部署) |
| 平台提供 Kubernetes 集群 | [Kubernetes 完整中心](#kubernetes-完整中心) |

## 中心架构

```mermaid
flowchart LR
    D[训练节点 daemon] -->|上报指标和摘要| E[中心入口]
    D -->|注册、心跳、领取任务| E
    Q[Grafana 或查询客户端] -->|查询指标| E
    E -->|时序读写| A[vmauth 读写路由]
    A --> V[VictoriaMetrics 写入、存储、查询]
    E -->|节点控制请求| C[节点注册与控制服务]
    C --> P[(PostgreSQL 会话与任务)]
```

## 单 Docker 团队独占部署

适用于只有本团队能访问中心端口的内网。训练节点只需中心地址，即可免 Token 注册、上报和查询。准备 Docker、OpenSSL 和 curl；收到镜像归档时先执行 `docker load -i /实际路径/镜像.tar.gz`。

**1. 在中心服务器填写地址。** 把示例 IP 替换为训练节点可达的宿主机 IPv4，填写空闲的宿主机端口和实际镜像标签。跨机器访问时，`127.0.0.1` 指向训练节点自己。

```bash
CENTER_IP=192.0.2.10
CENTER_PORT=8443
CENTER_IMAGE=msmonitor-center:beta
CENTER_URL="http://$CENTER_IP:$CENTER_PORT"
```

**2. 在同一终端启动中心和 Grafana。**

```bash
docker run -d --name msmonitor-center \
  -p "$CENTER_IP:$CENTER_PORT:8443" -p 127.0.0.1:3000:3000 \
  -v msmonitor-center-data:/data "$CENTER_IMAGE" \
  --remote-write-url "$CENTER_URL" &&
printf '训练作业请复制：--remote-write-url %s\n中心宿主机看板：http://127.0.0.1:3000\n' "$CENTER_URL"
```

查看 `docker inspect -f '{{.State.Health.Status}}' msmonitor-center`，等待状态变为 `healthy`。

看板就绪后，执行 `docker logs msmonitor-center` 查看 Grafana 地址、租户的 Remote Write URL 和适用的凭据文件路径。Grafana 使用自定义宿主机端口或域名时，给中心容器设置 `MSMONITOR_GRAFANA_PUBLIC_ORIGIN`。若训练节点单独挂载凭据，可通过中心容器的 `MSMONITOR_WRITE_TOKEN_FILE` 和 `MSMONITOR_CA_FILE` 显示训练进程使用的文件路径。

查看各组件的详细日志可执行 `docker exec msmonitor-center tail -n 100 /data/center.log`。容器退出后，可在下次启动前执行 `docker cp msmonitor-center:/data/center.log ./center.log` 保存这次日志。

**3. 在训练环境接入。** 先安装对应版本的 msmonitor。将下面的示例 URL 整段换成第 2 步打印的值。后续训练与采集命令见[训练用户指南](../user_guide/msmonitor_instruct.md#下发采集配置)。

```bash
CENTER_URL='http://192.0.2.10:8443'
msmonitor start --output-dir /data/msmonitor --job-id job-42 --remote-write-url "$CENTER_URL"
```

**4. 确认连通并打开看板。** 在同一训练终端手动注册一个独立的测试节点。预期 HTTP 200，响应含 `session_id`，且 `remote_write_url` 为中心返回的完整写入路径。

```bash
curl -fsS -w '\nHTTP %{http_code}\n' -H 'Content-Type: application/json' \
  -d "{\"daemon_id\":\"probe-$(openssl rand -hex 8)\",\"instance_id\":\"smoke\"}" \
  "$CENTER_URL/api/v1/daemon/register"
```

在中心宿主机的浏览器中打开 [Grafana](http://127.0.0.1:3000)，首次登录使用默认账号 `admin` 和默认密码 `admin`。如果沿用已有数据卷，请使用原来的 Grafana 密码。训练产生指标后，选择作业名称和训练时间范围。通过个人电脑访问见[看板登录说明](../../../deploy/center/grafana/README.md#登录和查看训练作业)。

## 单 Docker 鉴权部署

在中心宿主机用同一个 Bash 终端完成以下步骤。统一镜像包含 Grafana。单团队共享文件接入选 A，多租户或作业调度器分发凭据选 B。

### 准备地址和证书

```bash
CENTER_IP=192.0.2.10
CENTER_PORT=8443
CENTER_IMAGE=msmonitor-center:beta
STATE="$HOME/msmonitor-center"
install -d -m 0700 "$STATE"
install -d -m 0755 "$STATE/config"
TENANT_ID=10  # 示例值，替换为本团队的租户编号
WRITE_URL="https://$CENTER_IP:$CENTER_PORT/insert/$TENANT_ID/prometheus/api/v1/write"
( set -C; openssl rand -hex 24 > "$STATE/config/grafana-admin-password" ) || test -s "$STATE/config/grafana-admin-password"
chmod 0644 "$STATE/config/grafana-admin-password"
```

租户 ID 由部署方分配，支持十进制整数 0 至 4294967295。除 0 外不能有前导零。Docker 鉴权和 Kubernetes 使用相同规则。在 center.json 中将编号写成字符串，写入路径、查询路径和 Grafana 选择的租户须一致。

把示例 IP 和镜像标签改为实际值。用域名访问时，在 `WRITE_URL` 中填写证书覆盖的域名，`CENTER_IP` 仍填用于 Docker 端口绑定的本机 IP。

已有服务器证书时，将证书链与私钥合并。以下命令按镜像运行组 GID 10001 授权读取，文件权限为 0640。

```bash
CERT_CHAIN=/实际路径/server-chain.pem
CERT_KEY=/实际路径/server.key
test -s "$CERT_CHAIN" && test -s "$CERT_KEY" &&
( umask 077; set -C; cat "$CERT_CHAIN" "$CERT_KEY" > "$STATE/config/tls.pem" ) &&
sudo chgrp 10001 "$STATE/config/tls.pem" &&
chmod 0640 "$STATE/config/tls.pem"
```

首次联调也可使用下面的命令生成测试证书。它与上面的证书准备命令二选一。以下示例假设客户端直接使用 `CENTER_IP` 访问，客户端需显式信任生成的 `test-ca.pem`。

```bash
(
  set -euo pipefail
  umask 077
  test ! -e "$STATE/config/tls.pem"
  test ! -e "$STATE/test-ca.pem"
  test ! -e "$STATE/test-server.key"
  openssl req -x509 -newkey rsa:2048 -nodes -days 7 \
    -subj "/CN=$CENTER_IP" -addext "subjectAltName=IP:$CENTER_IP" \
    -keyout "$STATE/test-server.key" -out "$STATE/test-ca.pem"
  cat "$STATE/test-ca.pem" "$STATE/test-server.key" > "$STATE/config/tls.pem"
  sudo chgrp 10001 "$STATE/config/tls.pem"
  chmod 0640 "$STATE/config/tls.pem"
)
```

### 单 Docker 使用共享接入目录

**A. 共享目录自动生成凭据。** 首次启动会将所选租户的凭据保存在数据卷，向共享目录发布写入和控制凭据。填写已创建的作业共享目录，确保容器 UID 10001 能写入、训练作业所属组能读取，推荐目录设置 setgid 以继承作业组。若使用上面的测试证书，执行 `install -m 0644 "$STATE/test-ca.pem" "$STATE/config/ca.pem"`。企业私有 CA 同理，只放公共证书；系统已信任的 CA 可省略。

```bash
SHARED=/mnt/share/team-a/msmonitor
# 仅共享接入需要此挂载点，同时挂载下方指定的可写共享目录。
mkdir -p "$STATE/config/enrollment"
ACCESS=(--mount "type=bind,src=$SHARED,dst=/etc/msmonitor/enrollment")
ARGS=(--enable-auth --remote-write-url "$WRITE_URL")
```

已有 `center.json` 的部署切换到共享接入时，中心沿用现有凭据。启动前须在原文件中补齐或核对以下两个字段，保留已有的 `tenants` 和 `i8_tokens`。

- `public_write_origin` 填写写入 URL 的 HTTPS 协议、主机和端口，例如 `https://monitor.example.com:8443`。
- `scope_accounts` 必须恰好包含一条绑定。键须为 `i8_tokens` 中已有的控制范围，值须为 `tenants` 中已有的租户编号字符串，并与写入 URL 路径中的租户一致。例如，选择租户 10 时填写 `"scope_accounts": {"demo-job": "10"}`。

### 使用显式凭据

**B. 显式配置租户和凭据。** 已有配置时放在 `$STATE/config/center.json`。首次部署可按[生成中心配置](#显式配置方式下生成中心配置和-token)操作。每个用户或团队使用各自的租户与凭据，内置 Grafana 绑定其中一个租户。使用上面选择的租户。

```bash
chmod 0644 "$STATE/config/center.json"
ACCESS=(-e MSMONITOR_GRAFANA_TENANT="$TENANT_ID")
ARGS=(--enable-auth)
```

### 启动并验证鉴权

完成 A 或 B 后执行：

```bash
docker run -d --name msmonitor-center --restart unless-stopped --stop-timeout 45 \
  -p "$CENTER_IP:$CENTER_PORT:8443" -p 127.0.0.1:3000:3000 \
  --mount "type=bind,src=$STATE/config,dst=/etc/msmonitor,readonly" \
  --mount type=volume,src=msmonitor-center-data,dst=/data \
  "${ACCESS[@]}" "$CENTER_IMAGE" "${ARGS[@]}"
docker inspect -f '{{.State.Health.Status}}' msmonitor-center
```

等待 `healthy`。A 按[训练侧共享目录接入](../user_guide/msmonitor_instruct.md#使用共享目录接入中心)挂载共享目录；B 按[准备作业凭据](#为训练作业准备凭据文件)分发。两种方式均用[鉴权接入检查](#从训练节点检查鉴权接入)确认无凭据返回 401、有效控制凭据注册返回 200。

#### 迁移共享接入地址

先停止旧中心容器并改名，留作备份。重建时保留原数据卷、共享目录和租户 ID。在上方部署命令中更新宿主机端口和 `WRITE_URL`，并在镜像名之后增加迁移参数。下面以 8443 改为 18443 为例。将示例地址替换为实际地址。

```bash
docker stop -t 45 msmonitor-center && docker rename msmonitor-center msmonitor-center-before-migration
OLD_ORIGIN='https://monitor.example.com:8443'
CENTER_PORT=18443
WRITE_URL="https://monitor.example.com:$CENTER_PORT/insert/$TENANT_ID/prometheus/api/v1/write"
ARGS=(--enable-auth --remote-write-url "$WRITE_URL" --migrate-shared-origin-from "$OLD_ORIGIN")
```

若使用自备 `center.json`，先将其中的 `public_write_origin` 改为新地址。然后重新执行[启动命令](#启动并验证鉴权)。中心核对共享清单中的地址、租户和控制范围及原凭据，再发布新清单。迁移失败时，可使用同一组参数重试。成功后，后续重建可以去掉迁移参数。训练作业改用新的 `--remote-write-url`，重启处理进程后生效。

#### 轮换共享目录中的 Token

控制 Token 轮换时，在自备 `center.json` 的对应授权范围内使用 `[旧 Token, 新 Token]` 的顺序。重建中心后，两者都能通过控制接口鉴权，共享目录发布新 Token。确认控制客户端已切换后，从中心配置移除旧 Token。

处理进程在启动时读取 `write.token`。使用自备 `center.json` 轮换写入 Token 后，先重建中心，确认共享目录已发布新凭据，再逐个重启相关训练节点的处理进程。通过 CLI 管理的作业，使用 `msmonitor stop` 后以原参数重新执行 `msmonitor start`。旧 Token 失效到处理进程重启之间，仍使用旧 Token 的上报会被拒绝，请安排轮换窗口并在重启后确认写入和回查。

## Kubernetes 完整中心

准备可用的 kubectl context、目标命名空间、VictoriaMetrics Operator、Ingress Controller、StorageClass 或对应持久卷，以及 PostgreSQL。平台需提供镜像仓库地址、可访问的 HTTPS 域名、目标命名空间中的 TLS Secret 和数据库连接串。

1. 在对应版本的仓库根目录操作。先设置 `TENANT_ID` 为本团队的租户编号，再按[生成中心配置](#显式配置方式下生成中心配置和-token)准备 `center.json`，设置 `cluster` 中的实际值。已有 K8s 配置时，沿用已有文件。
2. 将可由集群节点拉取的完整镜像地址填入 `cluster.image`。已有发布镜像可直接使用。自行构建时，先执行 `docker build -t "$IMAGE" deploy/center/control && docker push "$IMAGE"`，其中 `IMAGE` 为有推送权限的仓库地址和版本标签。
3. 按以下顺序执行。两个连接串文件各填一行，运行账号用于读写状态，迁移账号需能创建表。预检通过后正式安装。

```bash
STATE="$HOME/msmonitor-center"
KCFG="$HOME/msmonitor-center-k8s"
CTX="$(kubectl config current-context)"
install -d -m 0700 "$KCFG"
umask 077
cp -n "$STATE/config/center.json" "$KCFG/center.json"
vi "$KCFG/center.json"
vi "$KCFG/database-url" "$KCFG/migration-database-url"
python3 deploy/center/control/install_k8s.py --config "$KCFG/center.json" --context "$CTX" --check &&
python3 deploy/center/control/install_k8s.py --config "$KCFG/center.json" --context "$CTX"
```

正式安装命令自动执行迁移、授权和运行账号权限检查。两个连接串须指向同一数据库。迁移账号需拥有中心 schema 和表或具备相应授权权利；安装器授予运行账号 schema 的 USAGE、会话表的读写、任务表的读取及更新、摘要表的读取及插入权限。授权或验证失败时安装在发布工作负载前停止。默认三个存储 Pod 需要三个可调度的宿主机拓扑域。

训练节点使用 `cluster.host` 对应的 Ingress HTTPS 地址。外部端口由平台的 Ingress Controller Service 或负载均衡器配置，通常是 `443`。自定义端口时请记录平台实际暴露的端口。完整安装已包含时序读写；若只需这部分，可按[时序组件独立部署说明](msmonitor_center_metrics.md)直接配置 YAML，该模板默认保留 `30d`。

完成后按[鉴权接入检查](#从训练节点检查鉴权接入)验证注册。

## 常见问题

| 看到的现象 | 要做什么 |
| --- | --- |
| Docker 报端口已占用 | 改宿主机的 `CENTER_PORT`，保留映射右侧的 8443，重新启动后复制新的写入地址。复用共享接入数据卷时，按[地址迁移步骤](#迁移共享接入地址)操作。若冲突的是 3000，改 Grafana 映射左侧端口。 |
| 训练节点连接被拒绝或超时 | 从训练环境检查地址、端口映射和内网连通性。 |
| HTTPS 证书验证失败 | 域名不匹配时使用证书所列域名。签发方不受信任时先核对网关证书链，确属私有 CA 时使用 `--ca-file` 或训练镜像的系统信任库。 |
| HTTP 401 或 403 | 检查所连中心是否启用鉴权、租户路径和凭据权限。 |

端口冲突后如需复用容器名，先执行 `docker inspect -f '{{.State.Status}}' msmonitor-center`。仅当状态为 `created` 且确认为本次创建失败的容器时，执行 `docker rm msmonitor-center`，再用调整后的端口运行启动命令。

## 进阶配置

### 显式配置方式下生成中心配置和 Token

在 Linux 上准备 Docker、Python 3、OpenSSL 和 curl，并进入与镜像版本对应的仓库根目录。下面的命令从模板生成 `center.json`，并分别生成写入、读取和控制 Token。已有配置时会保留原文件。

```bash
STATE="$HOME/msmonitor-center"
install -d -m 0700 "$STATE"
install -d -m 0755 "$STATE/config"
(
  umask 077
  python3 - "$STATE/config/center.json" "${TENANT_ID:-10}" <<'PY'
import json
import secrets
import sys
from pathlib import Path

out = Path(sys.argv[1])
cfg = json.loads(Path("deploy/center/center.json.example").read_text(encoding="utf-8"))
tenant = sys.argv[2]
cfg["tenants"] = {tenant: {}}
for role in ("write_token", "read_token"):
    cfg["tenants"][tenant][role] = secrets.token_hex(32)
cfg["i8_tokens"]["demo-job"] = secrets.token_hex(32)
try:
    with out.open("x", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
        f.write("\n")
except FileExistsError:
    print(f"Using existing configuration: {out}")
PY
)
```

生成命令使用 `TENANT_ID`（未设置时示例取 10）和控制范围 `demo-job`，下文命令沿用这两个值。新增租户或控制范围时，可运行 `openssl rand -hex 32` 生成新的 Token，每个用途分别生成。中心注册响应可返回写入 URL，凭据由部署方下发。

### 为训练作业准备凭据文件

在中心宿主机执行以下命令。单 Docker 使用默认路径。Kubernetes 部署先把 `CONF` 改为实际安装使用的 `center.json`。启用了外部 vmauth Secret 时，读写 Token 以平台实际配置为准。

```bash
CONF="$STATE/config/center.json"
(
  umask 077
  out=$(mktemp -d "$STATE/client-credentials.XXXXXX") || exit 1
  python3 - "$CONF" "$out" "${TENANT_ID:-10}" <<'PY'
import json
import sys
from pathlib import Path

cfg = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
out = Path(sys.argv[2])
for name, token in {
    "write.token": cfg["tenants"][sys.argv[3]]["write_token"],
    "read.token": cfg["tenants"][sys.argv[3]]["read_token"],
    "control.token": cfg["i8_tokens"]["demo-job"],
}.items():
    if not isinstance(token, str) or token.startswith("REPLACE_"):
        raise SystemExit(f"{name}: expected a single configured token")
    (out / name).write_text(token + "\n", encoding="utf-8")
print(f"Credentials directory: {out}")
PY
)
```

把 `write.token` 和 `control.token` 放进作业调度器的 Secret，提交一次作业时挂载给每个节点的 daemon。把 `read.token` 单独交给查询端。完整的 `center.json`、服务端私钥和含私钥的 `tls.pem` 都留在中心。若使用测试自签证书或客户端尚未信任的私有 CA，另外下发公共证书，例如上面生成的 `test-ca.pem`，并配置到 daemon 使用的信任库或 CA 文件。

### 从训练节点检查鉴权接入

在 daemon 实际运行的环境里执行，替换 `ORIGIN` 和 `CONTROL_TOKEN_FILE`。使用系统已信任的证书时，保持 `tls=()`。需要额外 CA 时，取消对应行的注释。

```bash
ORIGIN='https://192.0.2.10:8443'
CONTROL_TOKEN_FILE='/实际挂载路径/control.token'
tls=()
# tls=(--cacert /实际挂载路径/center-ca.pem)

# 无 Token 时预期 HTTP 401，表示 HTTPS 校验通过且中心已响应。
curl "${tls[@]}" -sS --connect-timeout 5 --max-time 10 \
  -o /dev/null -w 'HTTP %{http_code}\n' \
  -H 'Content-Type: application/json' -d '{}' \
  "$ORIGIN/api/v1/daemon/register"

# 带控制 Token，预期 HTTP 200 并返回 session_id。
# 测试使用独立 daemon_id，避免替换真实作业的会话。
probe_id="readme-probe-$(openssl rand -hex 8)"
printf 'Authorization: Bearer %s\n' "$(cat "$CONTROL_TOKEN_FILE")" |
  curl "${tls[@]}" -fsS --connect-timeout 5 --max-time 10 \
    -H @- -H 'Content-Type: application/json' \
    -d "{\"daemon_id\":\"$probe_id\",\"instance_id\":\"smoke\"}" \
    "$ORIGIN/api/v1/daemon/register"
```

这一步验证 HTTPS 和控制 Token。Remote Write、指标回查以及租户隔离可按[中心验收说明](../development_guide/msmonitor_center_test.md)执行。

### 从源码构建统一镜像

在仓库根目录执行 `bash deploy/center/build_image.sh msmonitor-center:beta`。可通过 `DEBIAN_MIRROR_URL`、`PIP_INDEX_URL`、`PIP_FALLBACK_INDEX_URL` 指定构建源。离线安装 Python 依赖时将目标架构的完整 wheel 集放入 `deploy/center/control/wheelhouse/`。发布验收使用同一镜像 digest。

## 常用配置

| 配置位置 | 参数 | 效果 |
| --- | --- | --- |
| Docker：启动示例 | `CENTER_IP`、`CENTER_PORT` | 选择宿主机监听地址和对外端口。Docker 映射右侧是镜像内固定监听端口 8443。若宿主机改用 18443，则映射为 `-p "$CENTER_IP:18443:8443"`，训练侧地址也使用 18443。 |
| Docker：启动命令 | `msmonitor-center-data:/data`（命名卷） | 保存时序数据和会话。重建时复用原卷，每个卷供一个中心实例使用。 |
| `center.json` | `tenants`、`i8_tokens` | 分别设置每租户的读写凭据和每个控制范围的凭据。 |
| `center.json` | `retention_period` | 时序数据默认保留 30 天（`30d`）。显式配置的保留期优先。 |
| 单 Docker 镜像参数 | `--remote-write-url`、`--enable-auth` | 参数写在镜像名后。前者在独占部署填写中心地址，在共享鉴权部署填写完整写入 URL，后者要求 Bearer 鉴权。已有鉴权部署继续要求鉴权。 |
| `center.json` | `public_write_origin`、`scope_accounts` | 使用已有 `center.json` 启用共享接入时两项必填。中心按地址和租户绑定核对 `--remote-write-url`。显式部署按需配置，建立绑定后注册响应会返回对应写入 URL。 |
| K8s：`center.json` 的 `cluster` | `host`、`tls_secret`、`ingress_class`、`gateway_namespace`、`gateway_pod_labels` | 选择 HTTPS 域名、证书、Ingress 控制器及允许访问中心的网关来源。 |
| 同上 | `storage_class`、`vmstorage_memory` | 选择持久卷类型及存储 Pod 内存请求和上限。省略时使用集群默认 StorageClass 和模板内存规格。 |
| 同上 | `i8_large_scale` | 启用后生成 4 个控制服务副本，每副本 CPU 上限 2 核、数据库池上限 16、并发上限 1024。滚动升级需额外预留数据库连接。 |
| 同上 | `external_vmauth_secret` | 默认由安装器生成时序读写鉴权 Secret。设为 `true` 时，平台预先维护 `msmonitor-i3-auth` 并负责凭据轮转。 |

完整的注册、写入、回查与租户隔离验证见[中心验收说明](../development_guide/msmonitor_center_test.md)。
