# msMonitor 集群作业级监控（beta）

在万卡及以上的分布式训练集群中，基于全量 Profiling 排查慢节点和慢链路，定位耗时长，存储开销大。

msMonitor 支持在生产训练中持续监控作业。训练节点按 Rank 和 Step 汇总事件，向中心上报指标。通过这些指标，可以快速找出快慢卡，比较不同通信域中被计算掩盖的通信时间占比，并查看计算、通信算子的耗时分布及核密度估计（KDE）分簇统计。需要核对具体执行过程时，可查看对应 Rank 的本地 Trace。

## 1. 整体架构

系统由训练节点和监控中心两部分组成。训练节点负责采集、逐 step 分析和本地 Trace 落盘，并向中心上报指标。监控中心通过 VictoriaMetrics 存储指标，由 Grafana 提供作业级查询和可视化。整体架构如下。

![集群作业级监控架构图](../figures/msmonitor_job_monitoring.png)

<p align="center"><em>图 1　集群作业级监控架构。实线表示数据链路，虚线表示控制链路。</em></p>

图中各组件按以下流程协作：

1. **配置与采集**：`msmonitor` CLI 启动 collector 和 processor。collector 向训练进程提供采集配置，MSPTI 按 rank 将事件写入本地 JSONL。
2. **节点内处理**：processor 增量读取 JSONL，按各 rank 的 step 区间归集事件，计算逐 step 指标，并将 Chrome Trace 写入节点本地输出目录。
3. **中心查询**：启用指标上报时，processor 通过 Prometheus Remote Write 将指标写入中心的 VictoriaMetrics，由 Grafana 查询并展示。

每个节点的 processor 读到任一 rank 的首个完整 step 后，向本节点的训练进程广播一次通信域采集请求。训练进程在后续 step 处理请求并写入当时的通信域信息；停止采集时仍会按原流程落盘最新的通信域信息。

## 2. 监控内容说明

msMonitor 提供指标看板（Metric）和事件时间线（Trace）。通过 Metric 可以从整个作业中找出耗时异常的 Step 和 Rank，再通过 Trace 查看对应 Rank 在该 Step 内的执行过程。两者默认同时启用，也可在启动时使用 `--monitor-target metric` 或 `--monitor-target trace` 单独启用其中一项。

> [!IMPORTANT]
>
> **逐步指标和 Trace 均依赖完整的 MSTX Step 区间。** 使用 PyTorch 原生优化器或其派生类时，训练前设置 `MSMONITOR_USE_DAEMON=1`，`torch_npu` 即可在 `optimizer.step()` 执行后自动标记 Step 边界。此时无需手动添加 Step 打点或调用 `torch_npu.profiler.dynamic_profile.step()`。
>
> 从检查点恢复训练时，步号设置及回滚注意事项见[断点续训](msmonitor_output.md#断点续训)。
>
> 自定义打点示例、分层指标及时间线泳道说明见[集群作业级监控交付件说明](msmonitor_output.md)。

### 2.1 指标看板（Metric）

Grafana 提供 L1～L3 三级监控看板。选择训练作业和时间范围后，可以先定位慢 Step 和快慢卡，再逐级排查耗时差异。

| 看板 | 查看内容 | 定位内容 |
| --- | --- | --- |
| L1：Step 耗时监控 | 各 Step 的平均、最大、最小耗时及快慢卡耗时差，节点连接和 Rank 上报情况 | 识别耗时异常的 Step 和缺报的 Rank。 |
| L2：打点与通算掩盖监控 | 按通信域和成员 Rank 对比自定义打点、计算、通信、重叠及空闲耗时 | 在慢 Step 中定位空闲时间较长或未掩盖通信耗时较高的 Rank。 |
| L3：并行域与算子监控 | 计算和通信算子的累计耗时趋势、域内 Rank 对比及单 Rank 的 KDE 分簇统计 | 定位耗时差异集中的算子类型，分析慢 Rank 上这些算子的调用次数和耗时分布变化。 |

#### L1：Step 耗时监控

在“Step 耗时”中查看每步平均耗时，勾选 `max`、`min` 可叠加最慢和最快 Rank 的曲线，勾选 `max_diff` 可查看两者的耗时差。在“节点连接”中展开 IP 查看该节点的 Rank，输入作业总 Rank 数可查缺报编号。

**补报数据何时可见？** 默认配置下，查看“最近 30 分钟”等随时间向前移动的范围时，L1 可以复用已计算的 Step 统计结果。该机制适用于长度固定、大于 60 秒且小于 1 小时的近实时窗口。每次增量查询都会重新读取上一个窗口末尾至少 60 秒的数据，以及本次新增时段的数据。

如果补报或重试的样本时间早于本次重读范围，相关 Step 的统计值可能暂时保持不变。缓存从上次全量扫描开始最多复用 120 秒，增量刷新不会延长这一期限。到期后的下一次滚动查询会重新计算当前窗口内的统计值。实际显示时间还取决于看板刷新间隔和查询耗时。

![图 2　L1 Step 耗时看板](../figures/msmonitor_grafana_l1_step.png)

<p align="center"><em>图 2　L1 Step 耗时看板</em></p>

#### L2：打点与通算掩盖监控

选择框架通信域（如 `dp`）和成员 Rank 范围，对比各组的 MSTX 打点耗时和计算、通信的重叠时间。排查慢 Step 时，在“Overlap Analysis”中选中该步，按 `Free` 或 `Communication(Not Overlapped)` 降序排列，找出空闲时间或未重叠通信时间最长的 Rank。

自定义打点的 `mean` 按调用次数加权，`max` 和 `min` 比较各 Rank 的单次平均耗时。Host 和 Device 的单次调用耗时可在时间线中分别查看。通算掩盖的 `mean` 按有效 Rank 等权平均。聚合规则见[L2 打点与通算掩盖监控](msmonitor_output.md#32-l2打点与通算掩盖监控)。

![图 3　L2 打点与通算掩盖看板](../figures/msmonitor_grafana_l2_overlap.png)

<p align="center"><em>图 3　L2 打点与通算掩盖看板</em></p>

#### L3：并行域与算子监控

在算子趋势中找出耗时上升的计算或通信算子，再在“域内 Rank 算子耗时对比”中固定该 Step 和通信域，比较各 Rank 的算子累计耗时。选择可疑的 Rank 和算子类型，在 KDE 分布中查看各耗时簇的调用次数和 P50、P99。

KDE 在单个 Rank 的单个 Step 内分组计算。每组有效样本少于 12 个时不切分，跨步同编号的簇也不一定对应同一执行位置。分簇规则及 Qwen3-1.7B 训练中 MatMulV2 的实测结果见[L3 并行域与算子监控](msmonitor_output.md#33-l3并行域与算子监控)。

![图 4　L3 并行域与算子看板](../figures/msmonitor_grafana_l3_operators.png)

<p align="center"><em>图 4　L3 并行域与算子看板</em></p>

### 2.2 事件时间线（Trace）

找到可疑的 Rank 和 Step 后，打开训练节点导出的 Trace 文件（文件名与 JSONL 同源：`msmonitor_trace_<pid>_<timestamp>_<rank>.json`），查看该 Rank 上的 Host、Device 打点以及计算、通信事件的先后和重叠关系。可使用 [MindStudio Insight](https://www.hiascend.com/developer/software/mindstudio/document)，或在 [Perfetto UI](https://ui.perfetto.dev/) 中选择 **Open trace file** 导入文件。

在采集节点的 `--output-dir` 下按作业查找 Trace。以下示例为作业 `job-1` 的 rank 0、step 1–5。

```text
<output-dir>/job-1/trace/step_1_5/msmonitor_trace_<pid>_<timestamp>_0.json
```

设置 `--trace-steps-per-file 1` 后，每步单独保存，格式仍为 Chrome Trace JSON。已有 [MindStudio DB](msmonitor_output.md#43-mindstudio-db) 文件时，请用 **MindStudio Insight** 打开。

各泳道的含义见[时间线泳道说明](msmonitor_output.md#42-时间线泳道说明)。

![图 5　MindStudio Insight 中多个 Rank 的 Step 1–5 时间线](../figures/msmonitor_insight_trace.png)

<p align="center"><em>图 5　MindStudio Insight 中多个 Rank 的 Step 1–5 时间线</em></p>

## 3. 快速部署

### 1. 部署监控中心

查看指标看板（Metric）时，需按[中心部署指南](../install_guide/msmonitor_center.md)部署监控中心。仅导出本地 Trace 时，可跳过此步骤。

### 2. 安装 msMonitor

在用户实际运行训练的 Python 环境中，按[安装指南](../install_guide/msmonitor_install_guide.md)安装与 Python 版本和系统架构匹配的 `mindstudio_monitor` wheel。监控进程和训练进程分开部署时，监控进程所在环境也需要安装该 wheel。训练脚本中的打点要求见[Step 识别与自定义打点](msmonitor_output.md#2-step-识别与自定义打点)。

### 3. 启动监控和训练

先在训练节点启动监控服务。以下示例使用默认输出，同时上报指标和导出本地 Trace。以下命令以显式鉴权为例，请替换地址、租户编号和 Token 文件路径。独占部署和共享目录鉴权的填法见[启动服务](#启动服务)。

```bash
TENANT_ID=10  # 替换为中心分配的租户编号
msmonitor start --output-dir /data/msmonitor --job-id job-1 \
    --remote-write-url "https://monitor.example.com/insert/$TENANT_ID/prometheus/api/v1/write" \
    --token-file /run/secrets/msmonitor-write-token
```

中心使用私有 CA 时，启动命令需加上 `--ca-file /path/to/ca.pem`。如只需要一种输出，可指定 `--monitor-target trace` 或 `--monitor-target metric`。

然后运行训练脚本。以下示例展示训练进程启动前的环境配置，并用作业已有的启动命令替换最后一行。

```bash
#!/usr/bin/env bash
export MSMONITOR_USE_DAEMON=1

# CANN 9.0.0 及以上版本会自动加载 msPTI。使用更早版本时，请按实际安装路径取消注释下一行。
# export LD_PRELOAD="/usr/local/Ascend/cann/lib64/libmspti.so${LD_PRELOAD:+:${LD_PRELOAD}}"

torchrun ... train.py ...
```

训练前或训练过程中，均可在监控服务所在的环境中执行以下命令开启采集。

```bash
msmonitor collect start
```

同一作业的所有节点使用相同的 `--job-id`。采用边车部署时，训练容器和边车需在相同的绝对路径挂载采集目录和 collector 的 socket 目录。

### 4. 查看结果

1. 在 Grafana L1 中选择实际作业和训练时间范围，再进入 L2 和 L3 查看明细。
2. 在训练节点的输出目录中检查各 rank 的 JSONL，并查看[事件时间线（Trace）](#22-事件时间线trace)。Chrome Trace 默认按每个 rank 最多 5 个 step 分文件。
3. 验证结束时，先[停止采集](#停止采集)，再[停止服务](#停止服务)。

## 4. msmonitor 采集命令与输出说明

### 命令用法与采集启动条件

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
| `--output-dir` | 必选 | 采集结果根目录。每个作业的数据保存在独立的 `<output-dir>/<job-id>/` 子目录下。 |
| `--job-id` | 必选 | 作业名称，对应看板中的 `job_name`。 |
| `--monitor-target` | 可选 | 默认 `trace,metric`。<br/>• trace：导出本地 trace 文件，详见[输出结果文件说明](#输出结果文件说明)。<br/>• metric：通过 Remote Write 上报。独占部署只需填写中心地址到 `--remote-write-url`。鉴权部署还需指定 Token 文件或挂载共享接入目录。 |
| `--remote-write-url` | 含 `metric` 时必选，仅采集 `trace` 时可省略 | 直接连接中心，忽略代理设置。独占部署填 HTTP(S) 地址（如 `https://[2001:db8::1]:8443`），共享接入填 HTTPS 地址，显式鉴权填含租户路径的完整 HTTPS 写入 URL。 |
| `--trace-steps-per-file` | 可选 | 每个 rank 的单个 Chrome Trace 文件最多包含的 step 数，默认 5。 |
| `--trace-keep-files` | 可选 | 本次运行中每个 rank worker 保留的最近 trace 文件数，默认值 100，0 表示不清理。 |
| `--token-file` | 可选 | Remote Write 写入 Token 的文件路径。使用共享接入目录时自动读取，无需指定。 |
| `--ca-file` | 可选 | 私有 CA 的公共证书路径。省略时使用系统信任库。 |
| `-f, --follow` | 可选 | 指定后，`msmonitor start` 执行完不返回，终端实时输出 collector 与 processor 两个子进程的日志；`Ctrl+C` 或在另一终端执行 `msmonitor stop` 都会停止这两个进程。不指定时，`msmonitor start` 执行完立即返回。 |

命令执行后会打印 msmonitor 的 LOGO 和一张结果表格，给出输出目录、日志目录、进程 pid 等关键信息。

团队独占部署时，把启动中心时填写的中心地址原样传给训练侧的 `--remote-write-url`，例如 `http://192.0.2.10:8443`。该模式无需共享目录或 Token。部署命令和连接问题排查见[中心安装指南](../install_guide/msmonitor_center.md#启动中心容器)。

### 使用共享目录接入中心

如果训练环境已按[中心部署指南](../install_guide/msmonitor_center.md#使用共享目录自动接入可选)配置共享接入目录 `/etc/msmonitor/enrollment`，启动时只需在 `--remote-write-url` 中填写中心的 HTTPS 地址。msMonitor 会从共享目录读取指标上报所需的配置和凭据。

```bash
msmonitor start --output-dir /path/to/output --job-id job-1 \
  --remote-write-url https://monitor.example.com:8443
```

### 下发采集配置

```bash
# 默认采集 Marker、Communication 和 Kernel，每份 JSONL 最多 100,000 行，保留 10 份
msmonitor collect start

# 自定义采集示例：每份 JSONL 最多 5,000 行，保留 5 份
msmonitor collect start --mspti-activity-kind Kernel \
    --json-rotate-log-lines 5000 --json-rotate-log-files 5
```

`collect start` 的参数如下：

| 参数名 | 可选/必选 | 说明 |
| --- | --- | --- |
| `--mspti-activity-kind` | 可选 | 采集数据类型，多个值以逗号分隔，区分大小写。默认采集 `Marker,Communication,Kernel`；`Marker` 用于识别训练 Step，始终下发，未指定时自动补充。<br>可选值：Marker、Kernel、Communication、API、AclAPI、NodeAPI、RuntimeAPI。 |
| `--json-rotate-log-lines` | 可选 | 每份 JSONL 的最大行数，默认 100,000，取值范围为 100～500,000。 |
| `--json-rotate-log-files` | 可选 | 每个训练进程默认保留最近 10 份 JSONL（含正在写入的文件），超出后自动删除最早的文件。可设为大于等于 2 的整数，设为 `-1` 则保留全部文件。 |

> [!NOTE]
>
> - 监控服务启动后，可在训练前或训练过程中开启采集。训练进程在下一次轮询时获取采集配置。
> - 每次启动新的训练任务时，需重新执行 `msmonitor collect start`。切换作业前请先停止采集。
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

`stop` 先向 collector 下发停止配置并回收 collector，再停止 processor 并等待其处理完自行退出（不会超时强行终止），最后清理 `~/.msmonitor` 下的运行时状态文件。若要确保所有训练进程都收到停止配置，先执行 `msmonitor collect stop`，再执行 `msmonitor stop`。

### 输出结果文件说明

`collect start` 下发的配置生效后，训练进程开始采集并落盘。不同作业可以共用一个输出根目录。重复使用同一个 `--job-id` 会复用该作业的目录，如需分开保存，请使用新的作业名或输出根目录。

每行 JSONL 记录一条性能数据。作业名中的特殊字符会转义为安全的目录名，例如 `team/train` 对应 `team%2Ftrain`。超长目录名使用摘要，看板仍显示原始作业名。

启用 Trace 时，目录示例如下。每个 rank 通过 MSTX 的 `default` 域中名为 `step N` 的区间识别 step，`N` 为数字。Host 和 Device 事件按各自的打点区间归集。step 耗时优先使用 Device 区间，只有 Host 打点时使用 Host 区间。

```text
<output-dir>/<job-id>/
├── jsonl/msmonitor_<pid>_<timestamp>_<rank>.jsonl
├── trace/step_1_5/msmonitor_trace_<pid>_<timestamp>_<rank>.json
└── log/
```

### 日志说明

collector 与 processor 各自输出一份日志，默认写入 `<output-dir>/<job-id>/log`。每次启动新建一个文件，每类日志只保留最近 5 份，避免无限堆积：

```text
<output-dir>/<job-id>/log/msmonitor_collector.<host>.<user>.log.<timestamp>
<output-dir>/<job-id>/log/msmonitor_processor.<host>.<user>.log.<timestamp>
```

需要实时查看这两份日志时，在[启动服务](#启动服务)时加上 `--follow` 参数。

`~/.msmonitor` 下的运行时状态文件由 CLI 自动管理，无需手工修改：

| 文件 | 说明 |
| --- | --- |
| `.ready` | collector 的 pid，collector 退出时删除。 |
| `.socket` | collector 监听的 socket 路径。 |
| `.config.json` | `msmonitor start` 的进程级参数，供 `collect start` 复用。 |
| `.processor.pid` | processor 的 pid。 |
