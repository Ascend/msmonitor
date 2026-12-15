# 部署 msMonitor 指标监控中心

监控中心（beta）接收训练节点上报的指标，供用户在 Grafana 中查看。仅在训练节点导出本地 Trace 时，可跳过中心部署。

## 选择部署方式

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

以下两种方式均可获取包含 Grafana 的监控中心镜像。Docker 和 Kubernetes 单实例部署使用同一个镜像。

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

例如，仅构建中心服务：

```bash
docker build --target center -t msmonitor-center:base deploy/center
```

## Docker 部署

### 启动中心容器

在中心服务器上执行。将 `CENTER_IP` 换成训练节点能访问的中心服务器网卡 IP。Docker 用它绑定上报端口，中心用它生成训练侧写入地址。多网卡服务器可用 `ip -br addr` 查看本机地址。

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

**查看连接地址**。在中心服务器执行：

```bash
docker logs -f "$NAME"
```

从 `Training (...)` 行复制 `--remote-write-url` 参数给训练节点，从 `Grafana` 行查看看板地址。按 Ctrl+C 退出日志查看，容器会继续运行。要核对宿主机端口映射，可执行 `docker port "$NAME"`。免鉴权部署使用新数据卷时，Grafana 首次登录账号和密码均为 `admin`。

默认密码无法登录？请参见[重置 Grafana 管理员密码](#重置-grafana-管理员密码)。

- [训练侧启动示例](#训练侧启动示例)
- [从个人电脑访问看板](#从个人电脑访问看板)

#### 训练侧启动示例

在训练节点执行，将示例地址替换为中心日志中 `Training (...)` 行显示的地址。

```bash
msmonitor start --output-dir /data/msmonitor --job-id job-1 --remote-write-url http://192.0.2.10:8443
```

#### 从个人电脑访问看板

在个人电脑执行以下命令，将用户名和服务器地址换为实际值。命令将个人电脑的 `3000` 端口转发到中心服务器的 `127.0.0.1:3000`（Grafana 端口）。保持 SSH 连接，在浏览器打开 <http://127.0.0.1:3000>。如果部署时修改了 `GRAFANA_PORT`，将命令中第二个 `3000` 换为该值。

```bash
ssh -N -L 3000:127.0.0.1:3000 用户名@中心服务器IP
```

### 启动多租户鉴权中心

多个训练作业或团队同时使用一个中心时，管理员按租户分发写入和查询 Token。这样，各团队可以使用同一地址上报指标，中心只允许凭据持有者访问授权租户的数据。下图以写入为例：训练节点先用受信任的 CA 验证中心证书，再通过 HTTPS 发送本租户的写入 Token。

![共享中心按租户验证指标写入权限](../figures/msmonitor_tenant_auth.png)

**首次启动。** 在中心服务器进入与镜像版本对应的仓库根目录，把下面的 IP 换成训练节点可访问的中心服务器地址，镜像名换成本机已有的标签：

```bash
bash deploy/center/start_auth.sh 192.0.2.10 msmonitor-center:beta
docker logs -f msmonitor-center
```

脚本会创建第一个租户（默认编号 `10`），生成访问凭据和 Grafana 初始密码，并启动容器。正式部署请先[配置已有证书](#证书配置)。

#### 生成的配置与凭据

默认容器名为 `msmonitor-center`，文件生成在中心服务器的 `$HOME/msmonitor-center` 下。下表中的 `<随机后缀>` 由脚本生成，实际凭据目录以脚本输出的“凭据目录”为准。自定义 `NAME` 时，根目录对应为 `$HOME/$NAME`。

| 文件路径 | 用途 |
| --- | --- |
| `client-credentials.<随机后缀>/write.token` | 训练节点上报指标使用的写入 Token |
| `client-credentials.<随机后缀>/read.token` | 查询客户端使用的读取 Token |
| `client-credentials.<随机后缀>/control.token` | 节点注册与心跳使用的控制 Token |
| `config/center.json` | 管理租户编号、读写 Token 和控制凭据；新增租户时由中心管理员修改 |
| `config/tls.pem` | 中心 HTTPS 证书链和服务器私钥，保留在中心服务器 |
| `config/ca.pem` | 测试证书或私有 CA 的公共证书，供训练节点验证中心身份 |
| `config/grafana-admin-password` | Grafana 初始管理员密码，登录账号为 `admin` |

复用已有 `center.json` 时，脚本按 `TENANT_ID` 选择租户。该租户只有一个绑定的控制范围时自动选用，否则通过 `CONTROL_SCOPE` 指定。控制 Token 按 `[旧, 新]` 轮换时导出新 Token。

内置 Grafana 已配置查询凭据，使用 Grafana 账号和密码登录即可；复用数据卷时沿用原密码。

#### 证书配置

- **测试部署**。首次启动且未准备 `config/tls.pem` 时，脚本自动生成有效期为 7 天的自签名证书。公共证书为 `config/ca.pem`，私钥为根目录下的 `test-server.key`，合并文件为 `config/tls.pem`。
- **正式部署**。启动前将服务器证书链和私钥合并到 `config/tls.pem`。证书的 SAN 应包含训练侧访问的 IP 或域名；通过域名访问时，用 `CENTER_HOST` 指定该域名。使用私有 CA 时，将 CA 公共证书放到 `config/ca.pem`；客户端系统已信任的 CA 可使用系统信任库。

例如，使用默认容器名时，在首次启动脚本前执行以下命令。将证书链和私钥路径换成实际路径。

```bash
install -d -m 0755 "$HOME/msmonitor-center/config"
(umask 077; set -C; cat /path/to/server-chain.pem /path/to/server.key > "$HOME/msmonitor-center/config/tls.pem")
```

#### 训练侧接入

将 `write.token` 和 `ca.pem` 复制到训练环境（例如 `/data/msmonitor-auth/`），在训练节点执行。写入 URL 使用中心日志 `Training (...)` 行中的实际地址；使用系统已信任的证书时可省略 `--ca-file`。

```bash
msmonitor start --output-dir /data/msmonitor --job-id job-1 \
  --remote-write-url https://192.0.2.10:8443/insert/10/prometheus/api/v1/write \
  --token-file /data/msmonitor-auth/write.token --ca-file /data/msmonitor-auth/ca.pem
```

凭据也可放在同租户的共享存储中，将上述文件路径改为训练环境中的共享路径即可。

#### 使用共享目录自动接入（可选）

在中心服务器准备租户专用共享目录。目录组应为训练进程所属组，中心容器通过该组写入凭据。可用 `chmod 2770 /path/to/team-share` 赋予目录组写入和进入权限，并让新文件继承目录组。首次启动时传入该目录的绝对路径。

```bash
bash deploy/center/start_auth.sh "$CENTER_IP" "$CENTER_IMAGE" /path/to/team-share
```

中心向该目录写入 `client.json`、`write.token`、`control.token` 及所需的 `ca.pem`。在各训练容器的 `docker run` 命令中添加以下挂载参数，源路径使用训练宿主机上的实际共享路径：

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

### Kubernetes 单实例中心

如果训练环境已由 Kubernetes 管理，可以在同一个集群部署一个带 Grafana 的 msMonitor 中心。此示例用于受信任的内网，训练侧使用 HTTP 上报。中心运行一个 Pod，集群有一个能运行该 Pod 的工作节点即可。Kubernetes 用 Service 提供固定访问地址，用持久卷保存指标和看板数据。

1. **连接集群。** 从平台控制台获取 kubeconfig，或由集群管理员提供。它是 `kubectl` 连接集群的配置文件。下面的命令在有 `kubectl` 的电脑上执行。命名空间用于组织部署资源，示例使用 `msmonitor-system`。如果平台已分配命名空间，使用分配的名称。

   ```bash
   export KUBECONFIG=/path/to/kubeconfig
   kubectl cluster-info
   kubectl create namespace msmonitor-system
   ```

2. **部署镜像。** 从仓库根目录打开下方 YAML。按需修改 `image` 和存储容量。集群有默认 StorageClass 时会自动申请磁盘，否则填写平台提供的 `storageClassName`。如果使用自定义命名空间，同时修改 YAML 的 `--remote-write-url` 中的命名空间。镜像仓库需要认证时，在工作负载中配置平台提供的 `imagePullSecrets`。 [单实例 YAML](../../../deploy/center/k8s-standalone.yaml)

   ```bash
   kubectl -n msmonitor-system apply -f deploy/center/k8s-standalone.yaml
   kubectl -n msmonitor-system rollout status deployment/msmonitor-center
   kubectl -n msmonitor-system get pods,pvc,svc
   ```

3. **启动上报。** 在同一 Kubernetes 集群的训练环境内执行。这个地址由 Service 名和命名空间组成，中心 Pod 重建后仍可使用。

   ```bash
   msmonitor start --output-dir /data/msmonitor --job-id job-1 \
     --remote-write-url http://msmonitor-center.msmonitor-system:8443
   ```

   训练机在集群外时，请平台为上报端口 `8443` 提供训练网络可达的内网入口，例如内网负载均衡。将 YAML 和训练命令中的 `--remote-write-url` 换为该入口的实际地址及端口。 [Kubernetes Service](https://kubernetes.io/docs/concepts/services-networking/service/)

4. **打开看板。** 在个人电脑执行端口转发并保持终端打开，在浏览器访问 `http://127.0.0.1:3000`。新数据卷首次登录的账号和密码均为 `admin`。

   ```bash
   kubectl -n msmonitor-system port-forward service/msmonitor-center 3000:3000
   ```

### Kubernetes 独立部署指标读写服务

供平台管理员单独部署指标接收、存储和查询服务。准备好 Kubernetes 集群、VictoriaMetrics Operator、持久存储和 HTTPS 入口后，配置租户 Token 并部署 `deploy/center/metrics/` 下的清单。

详细配置、部署命令和运维验证见[指标读写服务部署与运维](../development_guide/msmonitor_metrics_deployment.md)。

## 常见问题

查看中心启动和故障信息可运行 `docker logs --tail 50 "$NAME"`。

Docker 中心可用 `docker stop -t 45 "$NAME"` 停止，用 `docker start "$NAME"` 恢复。更换镜像时先停止并重命名旧容器，再用原容器名、原数据卷及原凭据启动新容器。

| 现象 | 处理方式 |
| --- | --- |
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
