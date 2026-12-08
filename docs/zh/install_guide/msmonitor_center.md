# 部署 msMonitor 中心（beta）

在一台 Linux 服务器上启动统一镜像，即可为训练节点提供上报入口，并在 Grafana 中查看作业指标。单 Docker 部署只需要镜像和宿主机工具，可以从任意目录执行。

| 使用场景 | 应执行的步骤 |
| --- | --- |
| 团队独占内网，允许能连到中心的客户端注册、上报和查询 | [准备镜像和地址](#准备镜像和地址) → [启动独占中心](#单-docker-团队独占部署) |
| 希望用 Token 控制访问，或首次验证鉴权 | [准备镜像和地址](#准备镜像和地址) → [启动鉴权中心](#单-docker-鉴权部署)，选择默认的文件分发方式 |
| 训练节点已经共用一个目录，希望自动分发凭据 | 同上，在鉴权部署提示时输入共享目录 |
| 已有 Kubernetes 集群和 PostgreSQL | 从 [Kubernetes 完整中心](#kubernetes-完整中心) 开始 |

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

## 准备镜像和地址

在**中心服务器的 Bash 终端**执行。需要可运行 `docker ps` 的账号、`ip`、curl 和 OpenSSL。显式鉴权还用到 Python 3。若收到的是镜像归档，先在文件所在目录执行 `docker load -i 文件名.tar.gz`，把文件名换成实际名称。手上只有源码时，先执行[从源码构建统一镜像](#从源码构建统一镜像)，再回到这里选择地址和镜像。

**复制下面整段。** 在提示时确认训练节点可达的本机 IPv4 和镜像标签。只检测到一个镜像时可直接回车。同一终端中，这段命令还会准备后面用到的就绪检查。端口空闲时保留默认值。如果提示端口占用，在粘贴代码前只改被占用的那一行，填写宿主机上的空闲端口。

另起实例或从零测试时，在粘贴前把 `NAME` 改成未用过的名字，并为各实例配置空闲端口。重建已有中心时，先按[清理环境](#清理环境)停止并改名备份旧容器，再使用原来的 `NAME`。启动命令用 `NAME` 作为容器名，数据保存在 `${NAME}-data`，宿主机配置保存在 `$HOME/$NAME` 下。

```bash
NAME=msmonitor-center  # Docker 容器名。首次鉴权可用 msmonitor-center-auth，从零测试可用 msmonitor-clean-test
CENTER_PORT=8443    # 训练节点上报端口。宿主机 8443 被占用时，例如改为 CENTER_PORT=18443
GRAFANA_PORT=3000   # 宿主机看板端口。宿主机 3000 被占用时，例如改为 GRAFANA_PORT=3301
{
  ip -br -4 addr
  docker image ls msmonitor-center
  candidate=$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for(i=1;i<NF;i++) if($i=="src"){print $(i+1);exit}}')
  mapfile -t images < <(docker image ls msmonitor-center --format '{{.Repository}}:{{.Tag}}' | grep -v ':<none>$')
  default_image=
  if [ "${#images[@]}" -eq 1 ]; then default_image=${images[0]}; fi
  read -rp "训练节点可达的中心 IPv4 [$candidate]：" CENTER_IP
  CENTER_IP=${CENTER_IP:-$candidate}
  read -rp "镜像名:标签 [$default_image]：" CENTER_IMAGE
  CENTER_IMAGE=${CENTER_IMAGE:-$default_image}
}
check_target() {
  ip -4 -o addr show | awk '{print $4}' | cut -d/ -f1 | grep -Fxq "$CENTER_IP" ||
    { echo "请从本机 IPv4 列表中选择中心地址"; return 1; }
  if docker container inspect "$NAME" >/dev/null 2>&1; then
    echo "容器名 $NAME 已被占用。重建时请先停止并改名备份旧容器；另起实例时请修改 NAME。"
    return 1
  fi
  docker image inspect "$CENTER_IMAGE" --format '镜像架构：{{.Architecture}}'
}
wait_center() {
  local status i
  for ((i=0; i<60; i++)); do
    status=$(docker inspect -f '{{.State.Status}}/{{.State.Health.Status}}' "$1") || return 1
    case "$status" in
      running/healthy) echo "中心已就绪"; return 0 ;;
      running/starting) sleep 5 ;;
      *) break ;;
    esac
  done
  echo "中心未就绪，最后状态为 $status"
  docker logs --tail 50 "$1"
  return 1
}
check_target
```

看到镜像架构后，在**同一个终端**选择下面一种部署方式。命令使用命名卷保存数据。首次测试独占和鉴权使用不同卷，以便以后分别重启。

## 单 Docker 团队独占部署

复制整段。中心就绪后会打印训练侧要填的地址和宿主机看板地址。新数据卷的 Grafana 首次登录账号和密码均为 `admin`。

```bash
CENTER_URL="http://$CENTER_IP:$CENTER_PORT"
(
  set -eu
  check_target
  docker run -d --name "$NAME" \
    -p "$CENTER_IP:$CENTER_PORT:8443" -p "127.0.0.1:$GRAFANA_PORT:3000" \
    -v "$NAME-data:/data" "$CENTER_IMAGE" --remote-write-url "$CENTER_URL"
  wait_center "$NAME"
  printf '训练侧：--remote-write-url %s\nGrafana：http://127.0.0.1:%s\n' "$CENTER_URL" "$GRAFANA_PORT"
)
```

在安装了对应版本 msmonitor 的**训练环境**执行下段，粘贴刚才打印的 URL。后续操作见[训练用户指南](../user_guide/msmonitor_instruct.md#下发采集配置)。在个人电脑打开远端看板见[看板登录说明](../../../deploy/center/grafana/README.md#登录和查看训练作业)。

```bash
{
  read -rp '中心 URL（http://地址:端口）：' CENTER_URL
  msmonitor start --output-dir /data/msmonitor --job-id job-42 --remote-write-url "$CENTER_URL"
}
```

看板就绪后，执行 `docker logs msmonitor-center` 查看 Grafana 地址、租户的 Remote Write URL 和适用的凭据文件路径。Grafana 使用自定义宿主机端口或域名时，给中心容器设置 `MSMONITOR_GRAFANA_PUBLIC_ORIGIN`。若训练节点单独挂载凭据，可通过中心容器的 `MSMONITOR_WRITE_TOKEN_FILE` 和 `MSMONITOR_CA_FILE` 显示训练进程使用的文件路径。

查看各组件的详细日志可执行 `docker exec msmonitor-center tail -n 100 /data/center.log`。容器退出后，可在下次启动前执行 `docker cp msmonitor-center:/data/center.log ./center.log` 保存这次日志。

## 单 Docker 鉴权部署

### 使用显式凭据

首次测试直接复制下方“启动并验证鉴权”的整段命令，在共享目录提示处回车。命令生成测试证书、看板密码和租户配置，导出 `write.token`、`read.token`、`control.token`，然后启动容器并验证注册权限。测试租户默认为 10，可在代码开头改为本团队的十进制编号（0 至 4294967295，除 0 外不带前导零）。

### 单 Docker 使用共享接入目录

如果已经有作业共享目录，执行同一段命令，在提示时输入它的绝对路径。请为本中心选择专用目录，保证中心可写、训练作业组可读。示例把目录所属组加入中心容器，目录应对该组可写并设置 setgid，使新文件继承作业组。首次启动由中心生成并发布凭据；复用已有 `center.json` 时，`public_write_origin` 须与中心 HTTPS 地址一致，`scope_accounts` 须恰好绑定一个控制范围和目标租户。

### 启动并验证鉴权

以下为 **IP 地址 + 7 天测试证书** 的首次部署流程。已有证书时，先按[使用已有证书](#使用已有证书)准备文件。容器名沿用准备步骤的 `NAME`，配置保存在 `$HOME/$NAME/config`。重建已有中心时，先按[清理环境](#清理环境)停止并改名备份旧容器，再用原 `NAME`、原卷和原配置部署。使用共享接入时，在提示处重新输入原共享目录。

首次部署需要换容器名或端口时，在同一个终端执行下面的命令，再执行后面的启动代码。为新实例填写未用过的 `NAME`，并按需修改两个端口。沿用准备步骤的设置时，直接执行启动代码。

```bash
NAME=msmonitor-clean-auth-test  # 新测试容器名，同时决定数据卷和配置目录
CENTER_PORT=7911    # 训练节点连接的中心端口
GRAFANA_PORT=7811   # 宿主机上的 Grafana 端口
ss -ltn "( sport = :$CENTER_PORT or sport = :$GRAFANA_PORT )"
```

如果 `ss` 列出了对应端口的监听记录，先换成其他空闲端口。启动代码会用 `CENTER_PORT` 重新计算 HTTPS 写入地址，容器内端口仍是 8443 和 3000。如果上一次启动失败且已按旧端口生成测试配置，为本次首次部署设置一个新的 `NAME`。已有共享中心换端口时按[地址迁移](#迁移共享接入地址)操作。

```bash
STATE="$HOME/$NAME"
TENANT_ID=10
ORIGIN="https://${CENTER_HOST:-$CENTER_IP}:$CENTER_PORT"
WRITE_URL="$ORIGIN/insert/$TENANT_ID/prometheus/api/v1/write"
(
  set -euo pipefail
  umask 077
  check_target
  printf '即将启动 %s，中心入口 %s，Grafana http://127.0.0.1:%s\n' "$NAME" "$ORIGIN" "$GRAFANA_PORT"
  read -rp '共享凭据目录（首次测试直接回车）：' SHARED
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
  tls=()
  if [ -s "$STATE/config/ca.pem" ]; then
    chmod 0644 "$STATE/config/ca.pem"
    tls=(--cacert "$STATE/config/ca.pem")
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
print("中心配置：", config)
print("客户端凭据：", out)
PY
    access+=(-e MSMONITOR_GRAFANA_TENANT="$TENANT_ID")
  fi
  if [ -e "$STATE/config/center.json" ]; then
    chgrp "$group" "$STATE/config/center.json"
    chmod 0640 "$STATE/config/center.json"
  fi
  docker run -d --name "$NAME" --restart unless-stopped --stop-timeout 45 \
    -p "$CENTER_IP:$CENTER_PORT:8443" -p "127.0.0.1:$GRAFANA_PORT:3000" \
    --mount "type=bind,src=$STATE/config,dst=/etc/msmonitor,readonly" \
    --mount "type=volume,src=$NAME-data,dst=/data" \
    "${access[@]}" "$CENTER_IMAGE" "${args[@]}"
  wait_center "$NAME"
  body=$(printf '{"daemon_id":"probe-%s","instance_id":"boot-1"}' "$(openssl rand -hex 8)")
  req=("${tls[@]}" --noproxy '*' -sS --connect-timeout 5 --max-time 10 -H 'Content-Type: application/json' -d "$body")
  url="$ORIGIN/api/v1/daemon/register"
  code=$(curl "${req[@]}" -o /dev/null -w '%{http_code}' "$url")
  echo "无 Token 注册：HTTP $code（预期 401）"
  test "$code" = 401
  test -r "$creds/control.token" || { echo "请检查 $creds/control.token 的作业组读权限"; exit 1; }
  code=$(printf 'Authorization: Bearer %s\n' "$(cat "$creds/control.token")" |
    curl "${req[@]}" -H @- -o "$STATE/register.json" -w '%{http_code}' "$url")
  echo "有控制 Token 注册：HTTP $code（预期 200）"
  test "$code" = 200
  python3 -c 'import json,sys; assert json.load(open(sys.argv[1]))["session_id"]; print("PASS：注册获得 session_id")' "$STATE/register.json"
  printf '训练侧写入地址：%s\n凭据目录：%s\nGrafana：http://127.0.0.1:%s\n看板管理员密码文件：%s\n' \
    "$WRITE_URL" "$creds" "$GRAFANA_PORT" "$STATE/config/grafana-admin-password"
)
```

### 交付说明

看到 **中心已就绪、HTTP 401、HTTP 200、PASS**，表示中心已通过 HTTPS 注册鉴权检查。打开打印的宿主机 Grafana 地址，使用 `admin` 和密码文件中的密码登录。复用已有 Grafana 数据卷时使用原密码。

| 使用方 | 从哪里取、怎么用 |
| --- | --- |
| 显式凭据的训练作业 | 从打印的凭据目录分发 `write.token` 和 `control.token`。指标上报传 `--remote-write-url 完整写入地址 --token-file 作业内的写凭据路径`；daemon 用控制 Token 注册和发送心跳。 |
| 共享目录的训练作业 | 把刚输入的目录只读挂到作业内的 `/etc/msmonitor/enrollment`，训练侧只填 `--remote-write-url 中心HTTPS地址`。详见[共享接入](../user_guide/msmonitor_instruct.md#使用共享目录接入中心)。 |
| 查询端 | 内置 Grafana 自动使用租户读凭据。显式配置的外部查询客户端使用 `read.token`。 |

使用测试证书时，还需要给训练客户端提供公共 `ca.pem`：显式接入将 `$STATE/config/ca.pem` 挂给训练进程并指定 `--ca-file`；共享接入由 CLI 从共享目录读取。服务端私钥和完整 `center.json` 留在中心。若要在另一台训练节点验证挂载的控制 Token 是否可用，接着执行[从训练节点检查鉴权接入](#从训练节点检查鉴权接入)。实际指标写入和回查见[中心验收说明](../development_guide/msmonitor_center_test.md)。

#### 迁移共享接入地址

仅在共享目录部署更换端口或域名时执行。在宿主机设置好原容器名、配置和共享目录，记录旧的 HTTPS 地址。复用原来的卷、配置、共享目录和租户。自备 `center.json` 时，先备份并更新其中的 `public_write_origin`；域名或 IP 变化时也要更新服务器证书。

```bash
# 同一部署终端已设置 NAME、STATE、TENANT_ID 和 CENTER_IP
{
  read -rp '原中心 HTTPS 地址（不含租户路径）：' OLD_ORIGIN
  read -rp '新的中心 HTTPS 地址（不含租户路径）：' ORIGIN
  read -rp '新的宿主机上报端口：' CENTER_PORT
  read -rp '原共享目录的绝对路径：' SHARED
}
WRITE_URL="$ORIGIN/insert/$TENANT_ID/prometheus/api/v1/write"
(
  set -eu
  test -s "$SHARED/client.json"
  docker stop -t 45 "$NAME"
  docker rename "$NAME" "$NAME-before-migration"
  docker run -d --name "$NAME" --restart unless-stopped --stop-timeout 45 \
    -p "$CENTER_IP:$CENTER_PORT:8443" -p "127.0.0.1:$GRAFANA_PORT:3000" \
    --group-add "$(id -g)" --group-add "$(stat -c %g "$SHARED")" \
    --mount "type=bind,src=$STATE/config,dst=/etc/msmonitor,readonly" \
    --mount "type=bind,src=$SHARED,dst=/etc/msmonitor/enrollment" \
    --mount "type=volume,src=$NAME-data,dst=/data" "$CENTER_IMAGE" \
    --enable-auth --remote-write-url "$WRITE_URL" --migrate-shared-origin-from "$OLD_ORIGIN"
  wait_center "$NAME"
)
```

中心核对卷和共享清单后发布新地址。成功后，训练作业改用新的中心地址，重启处理进程。后续重建可去掉迁移参数。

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

安装器显示 `Center workloads are ready` 后，在安装机执行[为训练作业准备凭据文件](#为训练作业准备凭据文件)，将凭据挂入训练作业。随后进入训练环境执行[从训练节点检查鉴权接入](#从训练节点检查鉴权接入)，确认经过 Ingress 可以注册。

## 清理环境

**只是暂停测试或重启时，保留容器和卷。** 在宿主机选择部署时通过 `NAME` 指定的容器。

```bash
docker ps -a --format '{{.Names}}  {{.Image}}  {{.Status}}'
read -rp '要检查的中心容器名：' NAME
docker inspect "$NAME" --format '{{range .Mounts}}{{.Type}} {{.Source}} -> {{.Destination}}{{"\n"}}{{end}}'
```

用 `docker stop -t 45 "$NAME"` 暂停，用 `docker start "$NAME"` 恢复。需要重建或更换镜像时，先执行下面的命令释放原容器名，再用原 `NAME`、原卷和原凭据部署。若备份名已存在，先选一个空闲的备份名。

```bash
docker stop -t 45 "$NAME" && docker rename "$NAME" "$NAME-before-rebuild"
```

**仅当确认要永久清空该测试中心时**，执行下面一段。命令从实际挂载中取出 `/data` 对应的命名卷，并要求输入卷名确认。删除该卷会清除训练指标、会话和看板状态。宿主机上的显式凭据和共享目录中的文件另行保管。

```bash
(
  set -eu
  volume=$(docker inspect "$NAME" --format '{{range .Mounts}}{{if and (eq .Destination "/data") (eq .Type "volume")}}{{.Name}}{{end}}{{end}}')
  test -n "$volume" || { echo '/data 使用的不是 Docker 命名卷，请核对上一步的挂载信息'; exit 1; }
  read -rp "永久删除 $NAME 和数据卷 $volume？输入完整卷名确认：" answer
  test "$answer" = "$volume" || { echo '已取消'; exit 0; }
  docker stop -t 45 "$NAME" && docker rm "$NAME" && docker volume rm "$volume"
)
```

## 常见问题

查看中心启动和故障信息可运行 `docker logs --tail 50 "$NAME"`。

| 现象 | 处理方式 |
| --- | --- |
| 容器名已占用 | 用 `docker ps -a` 找原容器。继续使用已停止的中心可执行 `docker start 容器名`。另起实例时，回到[准备镜像和地址](#准备镜像和地址)修改 `NAME`，卷名和配置目录会随之更改。 |
| Docker 提示端口已被占用 | 对照报错里的宿主机 IP 和端口。中心入口改 `CENTER_PORT`，Grafana 改 `GRAFANA_PORT`。首次鉴权部署可以直接执行[启动前的端口设置](#启动并验证鉴权)。已有共享中心变更端口按[地址迁移](#迁移共享接入地址)操作。 |
| 独占启动也提示 `Authenticated center requires /etc/msmonitor/tls.pem` | 检查是否挂载了鉴权配置、共享目录或以前用于鉴权的卷。鉴权卷重启时须挂回原证书和配置；测独占模式可换新卷。没有访问模式标记且已有 PostgreSQL 数据的旧卷也按鉴权处理。 |
| 证书校验失败 | 使用证书覆盖的 IP 或域名。测试或私有 CA 的客户端需信任相应公共证书；测试证书有效期为 7 天。 |
| 注册返回 401 | 检查 daemon 使用的 `control.token`；指标上报使用同一租户的 `write.token`。 |
| 从训练节点连不上，但宿主机自测成功 | 在训练节点核对中心 IP 和宿主机发布端口。鉴权部署可执行[从训练节点检查鉴权接入](#从训练节点检查鉴权接入)：无 Token 得到 401 表示 HTTPS 入口可达，带控制 Token 得到 200 表示允许注册。 |

## 进阶配置

下列各节由正文按场景引用。首次使用现成镜像并采用默认部署流程时，完成所选模式的启动和验证即可。

### 使用已有证书

鉴权中心默认读取 `$STATE/config/tls.pem`。已有服务器证书时，在执行鉴权启动代码前运行下段。仅当证书签发给域名时填写域名。`CENTER_IP` 仍用于 Docker 端口绑定。已有配置的中心沿用原文件。

```bash
STATE="$HOME/$NAME"
install -d -m 0700 "$STATE"
install -d -m 0755 "$STATE/config"
{
  read -rp '证书域名（直接用本机 IP 时回车）：' CENTER_HOST
  read -rp '服务器证书链路径：' CERT_CHAIN
  read -rp '服务器私钥路径：' CERT_KEY
  read -rp '私有 CA 公共证书路径（系统已信任时回车）：' CA_FILE
}
(
  set -euC
  umask 077
  test -s "$CERT_CHAIN" && test -s "$CERT_KEY" || { echo '请检查证书和私钥路径'; exit 1; }
  cat "$CERT_CHAIN" "$CERT_KEY" > "$STATE/config/tls.pem"
  if [ -n "$CA_FILE" ]; then cat "$CA_FILE" > "$STATE/config/ca.pem"; fi
)
```

完成后回到[启动并验证鉴权](#启动并验证鉴权)，在同一终端执行启动代码。容器会读取刚准备的证书。

### 显式配置方式下生成中心配置和 Token

本节供 Kubernetes 安装器使用。单 Docker 用户在[显式凭据流程](#使用显式凭据)一次生成配置和凭据文件。

在 Linux 上准备 Docker、Python 3、OpenSSL 和 curl，并进入与镜像版本对应的仓库根目录。下面的命令从仓库模板生成 `center.json`，并分别生成写入、读取和控制 Token。已有配置时会保留原文件。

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

看到 `$STATE/config/center.json` 后，返回 [Kubernetes 完整中心](#kubernetes-完整中心)，从第 2 步填写镜像地址并继续安装。

### 为训练作业准备凭据文件

单 Docker 显式鉴权流程已经导出了三个文件。以下用于从现有 Kubernetes 配置导出，先将 `CONF` 指向实际使用的配置文件。启用了外部 vmauth Secret 时，读写 Token 以平台实际配置为准。

```bash
CONF="$KCFG/center.json"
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

把 `write.token` 和 `control.token` 放进作业调度器的 Secret，提交一次作业时挂载给每个节点的 daemon。把 `read.token` 单独交给查询端。完整的 `center.json`、服务端私钥和含私钥的 `tls.pem` 都留在中心。若使用测试自签证书或客户端尚未信任的私有 CA，另外下发公共证书，例如单 Docker 联调时的 `config/ca.pem`，并配置到 daemon 使用的信任库或 CA 文件。

分发完成后，到已挂载 `control.token` 的训练环境执行下一节。

### 从训练节点检查鉴权接入

单 Docker 宿主机自测直接用[宿主机注册检查](#启动并验证鉴权)。本节用于在另一台训练节点或 Kubernetes 环境复查。先把导出的 `control.token` 和所需公共 CA 挂到客户端，再把 `ORIGIN` 和 `CONTROL_TOKEN_FILE` 换成该环境的真实值。使用系统已信任的证书时，保持 `tls=()`。需要额外 CA 时，取消对应行的注释。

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

在仓库根目录执行 `bash deploy/center/build_image.sh msmonitor-center:beta`。可通过 `DEBIAN_MIRROR_URL`、`PIP_INDEX_URL`、`PIP_FALLBACK_INDEX_URL` 指定构建源。离线安装 Python 依赖时将目标架构的完整 wheel 集放入 `deploy/center/control/wheelhouse/`。构建成功后，返回[准备镜像和地址](#准备镜像和地址)，在镜像提示处填写 `msmonitor-center:beta`。发布验收使用同一镜像 digest。

## 常用配置

| 配置位置 | 参数 | 效果 |
| --- | --- | --- |
| Docker：启动示例 | `CENTER_IP`、`CENTER_PORT` | 选择宿主机监听地址和对外端口。Docker 映射右侧是镜像内固定监听端口 8443。若宿主机改用 18443，则映射为 `-p "$CENTER_IP:18443:8443"`，训练侧地址也使用 18443。 |
| Docker：准备镜像和地址 | `NAME` | 指定容器名，同时决定命名卷 `${NAME}-data` 和宿主机目录 `$HOME/$NAME`。重建时沿用原名，从零测试时选未用过的名字。 |
| `center.json` | `tenants`、`i8_tokens` | 分别设置每租户的读写凭据和每个控制范围的凭据。 |
| `center.json` | `retention_period` | 时序数据默认保留 30 天（`30d`）。显式配置的保留期优先。 |
| 单 Docker 镜像参数 | `--remote-write-url`、`--enable-auth` | 参数写在镜像名后。前者在独占部署填写中心地址，在共享鉴权部署填写完整写入 URL，后者要求 Bearer 鉴权。已有鉴权部署继续要求鉴权。 |
| `center.json` | `public_write_origin`、`scope_accounts` | 使用已有 `center.json` 启用共享接入时两项必填。中心按地址和租户绑定核对 `--remote-write-url`。显式部署按需配置，建立绑定后注册响应会返回对应写入 URL。 |
| K8s：`center.json` 的 `cluster` | `host`、`tls_secret`、`ingress_class`、`gateway_namespace`、`gateway_pod_labels` | 选择 HTTPS 域名、证书、Ingress 控制器及允许访问中心的网关来源。 |
| 同上 | `storage_class`、`vmstorage_memory` | 选择持久卷类型及存储 Pod 内存请求和上限。省略时使用集群默认 StorageClass 和模板内存规格。 |
| 同上 | `i8_large_scale` | 启用后生成 4 个控制服务副本，每副本 CPU 上限 2 核、数据库池上限 16、并发上限 1024。滚动升级需额外预留数据库连接。 |
| 同上 | `external_vmauth_secret` | 默认由安装器生成时序读写鉴权 Secret。设为 `true` 时，平台预先维护 `msmonitor-i3-auth` 并负责凭据轮转。 |
