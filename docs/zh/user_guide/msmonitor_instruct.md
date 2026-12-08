# msMonitor 集群作业级监控（beta）

在万卡及以上的分布式训练集群中，基于全量 Profiling 排查慢节点和慢链路，定位耗时长，存储开销大。

msMonitor 提供面向生产训练的作业级常态监控，可随训练作业持续开启。系统结合在线指标（Metric）和节点本地 Trace，支持从作业总览下钻到单 rank 的事件时间线。训练变慢时，可以先通过 Grafana 看板定位慢 step、慢卡和慢节点，再结合通信域与算子指标缩小慢链路的排查范围。需要核对具体执行过程时，可查看对应 rank 的本地 Trace。

## 1. 整体架构

系统由训练节点和监控中心两部分组成。训练节点负责采集、逐 step 分析和本地 Trace 落盘，并向中心上报指标。监控中心通过 VictoriaMetrics 存储指标，由 Grafana 提供作业级查询和可视化。整体架构如下。

![集群作业级监控架构图](../figures/msmonitor_job_monitoring.png)

<p align="center"><em>图 1　集群作业级监控架构。实线表示数据链路，虚线表示控制链路。</em></p>

图中各组件按以下流程协作：

1. **配置与采集**：`msmonitor` CLI 启动 collector 和 processor。collector 向训练进程提供采集配置，MSPTI 按 rank 将事件写入本地 JSONL。此链路无需安装 Dynolog。
2. **节点内处理**：processor 增量读取 JSONL，按各 rank 的 step 区间归集事件，计算逐 step 指标，并将 Chrome Trace 写入节点本地输出目录。
3. **中心查询**：启用指标上报时，processor 通过 Prometheus Remote Write 将指标写入中心的 VictoriaMetrics，由 Grafana 查询并展示。

每个节点的 processor 读到任一 rank 的首个完整 step 后，向本节点的训练进程广播一次通信域采集请求。训练进程在后续 step 处理请求并写入当时的通信域信息；停止采集时仍会按原流程落盘最新的通信域信息。

## 2. 查看监控结果

- **指标看板（Metric）**。在 Grafana 中选择训练作业和时间范围，先定位慢 step 和异常 rank，再通过打点、并行域和算子指标缩小排查范围。
- **事件时间线（Trace）**。找到可疑的 rank 和 step 后，打开训练节点导出的 `trace.json`，查看该 rank 上的 Host、Device 打点以及计算、通信事件的先后和重叠关系。可使用 [MindStudio Insight](https://www.hiascend.com/developer/software/mindstudio/document)，或在 [Perfetto UI](https://ui.perfetto.dev/) 中选择 **Open trace file** 导入文件。

### L1：Step 耗时

在“Step 耗时”中查看每步平均耗时，勾选 `max`、`min` 可叠加最慢和最快 Rank 的曲线，勾选 `max_diff` 可查看两者的耗时差。在“节点连接”中展开 IP 查看该节点的 Rank，输入作业总 Rank 数可查缺报编号。

![图 2　L1 Step 耗时看板](../figures/msmonitor_grafana_l1_step.png)

*图 2　L1 Step 耗时看板*

### L2：打点与通算掩盖

选择框架通信域（如 `dp`）和成员 Rank 范围，对比各组的 MSTX 打点耗时和计算、通信的重叠时间。排查慢 Step 时，在“Overlap Analysis”中选中该步，按 `Free` 或 `Communication(Not Overlapped)` 降序排列，找出空闲时间或未重叠通信时间最长的 Rank。

![图 3　L2 打点与通算掩盖看板](../figures/msmonitor_grafana_l2_overlap.png)

*图 3　L2 打点与通算掩盖看板*

### L3：并行域与算子

在算子趋势中找出耗时上升的计算或通信算子，再在“域内 Rank 算子耗时对比”中固定该 Step 和通信域，比较各 Rank 的算子累计耗时。选择可疑的 Rank 和算子类型，在 KDE 分布中查看各耗时簇的调用次数和 P50、P99。

![图 4　L3 并行域与算子看板](../figures/msmonitor_grafana_l3_operators.png)

*图 4　L3 并行域与算子看板*

### 单 Rank Trace 时间线

在采集节点的 `--output-dir` 下按作业查找 Trace。以下示例为作业 `job-42` 的 rank 0、step 1–5。

```text
<output-dir>/trace/job-42/step_1_5/rank_0/trace.json
```

MindStudio DB 按单步导出，沿用相同的 rank 子目录，例如 `trace/job-42/step_1/rank_0/rank_0_trace.db`。

![图 5　MindStudio Insight 中多个 Rank 的 Step 1–5 时间线](../figures/msmonitor_insight_trace.png)

*图 5　MindStudio Insight 中多个 Rank 的 Step 1–5 时间线*

## 3. 快速部署

### 1. 部署监控中心

按[中心部署指南](../install_guide/msmonitor_center.md)部署监控中心。需要在单个容器中同时启动中心和 Grafana 时，请参见[带 Grafana 的单容器部署说明](../../../deploy/center/grafana/README.md)。部署完成后，准备中心的 HTTPS 写入 URL 和对应租户的写入 Token。中心使用私有 CA 时，还需准备 CA 公共证书。

### 2. 安装 msMonitor

在用户实际运行训练的 Python 环境中，按[安装指南](../install_guide/msmonitor_install_guide.md)安装与 Python 版本和系统架构匹配的 `mindstudio_monitor` wheel。监控进程和训练进程分开部署时，监控进程所在环境也需要安装该 wheel。逐 step 指标和 Trace 依赖 MSTX step 打点，作业已有的打点可以直接复用。

### 3. 启动监控和训练

先在训练节点启动监控服务。以下示例使用默认输出，同时上报指标和导出本地 Trace。以下命令以显式鉴权为例，请替换地址、租户编号和 Token 文件路径。独占部署和共享目录鉴权的填法见[启动服务](#启动服务)。

```bash
TENANT_ID=10  # 替换为中心分配的租户编号
msmonitor start --output-dir /data/msmonitor/job-42 --job-id job-42 \
    --remote-write-url "https://monitor.example.com/insert/$TENANT_ID/prometheus/api/v1/write" \
    --token-file /run/secrets/msmonitor-write-token
```

中心使用私有 CA 时，启动命令需加上 `--ca-file /path/to/ca.pem`。如只需要一种输出，可指定 `--monitor-target trace` 或 `--monitor-target metric`。

然后运行训练脚本。以下示例展示训练进程启动前的环境配置，并用作业已有的启动命令替换最后一行。

```bash
#!/usr/bin/env bash
export MSMONITOR_USE_DAEMON=1

torchrun ... train.py ...
```

待训练进程完成注册后，在监控服务所在的环境中下发默认采集配置。

```bash
msmonitor collect start
```

同一作业的所有节点使用相同的 `--job-id`。采用边车部署时，训练容器和边车需在相同的绝对路径挂载采集目录和 collector 的 socket 目录。

### 4. 查看结果

1. 在 Grafana L1 中选择实际作业和训练时间范围，再进入 L2 和 L3 查看明细。
2. 在训练节点的输出目录中检查各 rank 的 JSONL，并查看[单 Rank Trace 时间线](#单-rank-trace-时间线)。Chrome Trace 默认按每个 rank 最多 5 个 step 分文件。
3. 验证结束时，先[停止采集](#停止采集)，再[停止服务](#停止服务)。

## 4. 命令参考

### 命令格式和运行约束

```bash
msmonitor [OPTIONS] [SUBCOMMAND_ARGS]
```

`[OPTIONS]` 为 msmonitor 的可选参数和子命令，请参见[参数说明](#options)；`[SUBCOMMAND_ARGS]` 为对应子命令的参数。

**注意事项**

1. collector 在 Linux 账户主目录下监听 `dynolog_<hostUid>.sock`。训练进程需能通过相同的绝对路径访问该 socket。容器部署时，可将 collector 放在训练容器内，或让两个容器在相同路径共享 socket 所在目录。同一账户下不要同时启动占用该 socket 的 dynolog daemon。
2. `msmonitor start` 只负责拉起进程，不会开始采集；必须再执行 `msmonitor collect start` 才会向训练进程下发采集配置。
3. 状态目录固定为 `~/.msmonitor`。

<a name="options"></a>

### 参数说明

| 参数名 | 可选/必选 | 说明 |
| --- | --- | --- |
| `start` | 可选 | 拉起 collector 与 processor，不下发采集配置，详细介绍请参见[启动服务](#启动服务)。 |
| `collect start` | 可选 | 向训练进程下发采集配置，详细介绍请参见[下发采集配置](#下发采集配置)。 |
| `collect stop` | 可选 | 下发停止配置，collector 保持运行，详细介绍请参见[停止采集](#停止采集)。 |
| `stop` | 可选 | 停止 processor 与 collector，详细介绍请参见[停止服务](#停止服务)。 |
| `-h, --help` | 可选 | 获取 `msmonitor` 命令的使用帮助。 |
| `-V, --version` | 可选 | 显示 MindStudio 横幅、msmonitor 版本、构建时间与源码仓库信息。 |

### 启动服务

启动示例见[启动监控和训练](#3-启动监控和训练)。

`start` 的参数如下：

| 参数名 | 可选/必选 | 说明 |
| --- | --- | --- |
| `--output-dir` | 必选 | 采集结果目录，自动解析为绝对路径，同时作为 processor 的输入目录；后续 `collect start` 复用该值。 |
| `--job-id` | 必选 | 作业名称，对应看板中的 `job_name`。 |
| `--trace-steps-per-file` | 可选 | 每个 rank 的单个 Chrome Trace 文件最多包含的 step 数，默认 5。 |
| `--trace-keep-files` | 可选 | 本次运行中每个 rank worker 保留的最近 trace 文件数，默认值 100，0 表示不清理。 |
| `--remote-write-url` | metric 必填 | 直接连接中心，忽略代理设置。独占部署填 HTTP(S) 地址（如 `https://[2001:db8::1]:8443`），共享接入填 HTTPS 地址，显式鉴权填含租户路径的完整 HTTPS 写入 URL。 |
| `--token-file` | 可选 | Remote Write 写入 Token 文件路径，与 `--token` 二选一，两者同时指定会报错。 |
| `--token` | 可选 | 直接提供 Remote Write 写入 Token，与 `--token-file` 二选一，两者同时指定会报错；无需在每台机器上准备 token 文件。 |
| `--ca-file` | 可选 | 私有 CA 的公共证书路径。省略时使用系统信任库。 |
| `--monitor-target` | 可选 | 默认 `trace,metric`。<br/>• trace：导出本地 trace 文件，详见[输出结果文件说明](#输出结果文件说明)。<br/>• metric：通过 Remote Write 上报。独占部署只需填写中心地址到 `--remote-write-url`。鉴权部署还需提供显式 Token 或挂载共享接入目录。 |

命令执行成功后会打印 collector 的 pid、采集结果目录与日志路径。

> [!NOTE]
>
> - `start` 只执行一次：实例已在运行时再次执行只打印现有 pid 与日志路径，不会拉起或补齐任何进程；若传入的 `--output-dir` 与运行时不一致，会提示先执行 `msmonitor stop`。
> - `--output-dir` 不能包含 `=` 或换行，也不能与状态目录 `~/.msmonitor` 相同。

团队独占部署时，把启动中心时填写的中心地址原样传给训练侧的 `--remote-write-url`，例如 `http://192.0.2.10:8443`。该模式无需共享目录或 Token。部署命令和连接问题排查见[中心安装指南](../install_guide/msmonitor_center.md#单-docker-团队独占部署)。

### 使用共享目录接入中心

中心按[单 Docker 部署说明](../install_guide/msmonitor_center.md#单-docker-使用共享接入目录)发布接入文件。训练作业模板将同一个共享目录只读挂载到 `/etc/msmonitor/enrollment`。用 Docker 时，向训练容器启动命令加入下述参数。

```bash
--mount type=bind,src=/mnt/share/team-a/msmonitor,dst=/etc/msmonitor/enrollment,readonly
```

运行 `msmonitor start` 时，将中心的 HTTPS 地址填入 `--remote-write-url`。CLI 从共享目录读取租户和写入路径。填写完整的 HTTPS 写入 URL 时，该 URL 须与清单一致。

```bash
msmonitor start --output-dir /path/to/output --job-id job-42 \
  --remote-write-url https://monitor.example.com:8443
```

CLI 根据中心地址校验共享配置，然后将写入凭据和可选 CA 的文件路径传给指标处理组件。共享目录中的 `control.token` 供实现了注册和心跳的客户端读取，指标上报只使用写入 Token。共享目录已挂载但缺少 `client.json` 时，CLI 会提示先检查挂载并启动中心。独占作业使用无需凭据的启动方式时，请省略该目录挂载。凭据文件权限不足或地址不符时，检查共享配置和中心部署地址。作业模板只需配置一次，所有节点共用。

### 下发采集配置

```bash
# 按默认采集类型（Marker、Communication、Kernel）采集
msmonitor collect start

# 采集 Kernel 类数据，上报周期10s，单文件最多5000行，保留5份
msmonitor collect start --mspti-activity-kind Kernel \
    --report-interval-s 10 --json-rotate-log-lines 5000 --json-rotate-log-files 5
```

`collect start` 的参数如下：

| 参数名 | 可选/必选 | 说明 |
| --- | --- | --- |
| `--mspti-activity-kind` | 可选 | 采集数据类型，多个值以逗号分隔，默认为 `Marker,Communication,Kernel`，区分大小写。选择其他类型时会自动补充 `Marker`，用于识别训练 Step。<br>可选值：Marker、Kernel、Communication、API、AclAPI、NodeAPI、RuntimeAPI。 |
| `--report-interval-s` | 可选 | 采集上报周期，单位秒，默认值60，取值范围[0, 4294967295]，0表示沿用训练侧默认值60。 |
| `--json-rotate-log-lines` | 可选 | 单个JSONL文件的最大行数，取值范围[100, 500000]，默认值10000。<br>优先级：本参数 > 环境变量 `MSMONITOR_JSONL_ROTATE_LOG_LINES` > 默认值。 |
| `--json-rotate-log-files` | 可选 | 保留的JSONL文件份数，取值为-1或大于等于2，-1表示不清理，默认值-1。<br>优先级：本参数 > 环境变量 `MSMONITOR_JSONL_ROTATE_LOG_FILES` > 默认值。 |

> [!NOTE]
>
> - `collect start` 必须先执行过 `msmonitor start`：采集结果目录与 `--job-id` 复用 `start` 时保存的值，未执行过会提示配置错误。
> - 先启动 collector，再启动训练进程。待训练进程完成注册后下发采集配置。
> - 本工具独立使用，请勿同时使用 `npu-monitor` 和 `nputrace`。

### 停止采集

```bash
msmonitor collect stop
```

`collect stop` 只下发停止配置，collector 继续常驻，保证任意轮询间隔的 rank 都能拿到停止配置。各 rank 在自己的下一个轮询周期停止采集。

### 停止服务

```bash
msmonitor stop
```

`stop` 先回收 processor，再向 collector 下发停止配置后回收 collector，并清理 `~/.msmonitor` 下的运行时状态文件。需要确定性停止采集时，建议先执行 `msmonitor collect stop` 再执行 `msmonitor stop`。

### 输出结果文件说明

`collect start` 下发的配置生效后，训练进程开始采集并落盘。在用户设置的 `--output-dir` 下，即可找到采集到的性能数据文件：

- JSONL 格式：每行数据包含一条采集到的性能数据，方便用户后续分析；单个文件的最大行数与保留份数由 `--json-rotate-log-lines`、`--json-rotate-log-files` 控制。

启用 Trace 时，目录示例如下。每个 rank 通过 MSTX 的 `default` 域中名为 `step N` 的区间识别 step，`N` 为数字。Host 和 Device 事件按各自的打点区间归集。step 耗时优先使用 Device 区间，只有 Host 打点时使用 Host 区间。

```text
<output-dir>/
├── msmonitor_<pid>_<timestamp>_<rank>.jsonl
└── trace/<job_id>/step_1_5/rank_<rank>/trace.json
```

### 日志说明

collector 与 processor 各自输出一份日志，默认写入 `<output-dir>/log`。每次启动新建一个文件，每类日志只保留最近 5 份，避免无限堆积：

```text
<output-dir>/log/msmonitor_collector.<host>.<user>.log.<timestamp>
<output-dir>/log/msmonitor_processor.<host>.<user>.log.<timestamp>
```

`~/.msmonitor` 下的运行时状态文件由 CLI 自动管理，无需手工修改：

| 文件 | 说明 |
| --- | --- |
| `.ready` | collector 的 pid，collector 退出时删除。 |
| `.socket` | collector 监听的 socket 路径。 |
| `.config.json` | `msmonitor start` 的进程级参数，供 `collect start` 复用。 |
| `.processor.pid` | processor 的 pid。 |

### 退出码

命令执行结束后通过进程退出码表示执行结果，可在执行后紧跟 `echo $?` 查看。退出码为 `0` 表示成功，非 `0` 表示失败，含义见下表。以缺少 `--output-dir` 为例，终端会打印如下内容并返回退出码 `2`：

```bash
$ msmonitor start --job-id job-42
msmonitor start: error: the following arguments are required: --output-dir
$ echo $?
2
```

| 退出码 | 说明 |
| --- | --- |
| 0 | 执行成功，包括“未运行时执行停止”这类幂等场景。 |
| 1 | 被 `Ctrl-C` 中断。 |
| 2 | 参数、配置或后端交互错误，如 `--output-dir` 缺失、collector 拉起失败、配置下发失败；终端会输出 `config error: <原因>`。 |
