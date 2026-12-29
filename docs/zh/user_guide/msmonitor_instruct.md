# msMonitor 集群作业级监控（beta）

在万卡及以上的分布式训练集群中，基于全量 Profiling 排查慢节点和慢链路，定位耗时长，存储开销大。

msMonitor 支持在生产训练中持续监控作业。训练节点按 Rank 和 Step 汇总事件，默认将指标和 Trace 保存到本地，也可将指标上报到监控中心。通过这些指标，可以快速找出快慢卡，比较不同通信域中被计算掩盖的通信时间占比，并查看计算、通信算子的耗时分布及核密度估计（KDE）分簇统计。需要核对具体执行过程时，可查看对应 Rank 的本地 Trace。

## 1. 整体架构

训练节点负责采集、逐 Step 分析和文件导出。需要集中查看指标时，可部署监控中心，通过 VictoriaMetrics 存储指标，由 Grafana 提供作业级查询和可视化。

![集群作业级监控架构及从指标定位到时间线分析的流程](../figures/msmonitor_job_monitoring.png)

<p align="center"><em>图 1　集群作业级监控架构与快慢卡分析流程</em></p>

图中各组件按以下流程协作：

1. **配置与采集**：`msmonitor` CLI 启动 collector 和 processor。collector 向训练进程提供采集配置，MSPTI 按 Rank 将事件写入本地 JSONL。
2. **节点内处理**：processor 增量读取原始 JSONL，按 Rank 和 Step 汇总事件，默认将 Metric JSONL 和 Chrome Trace 写入本地作业目录。
3. **指标上报（可选）**：指定 `--remote-write-url` 后，processor 通过 Prometheus Remote Write 将指标上报到 VictoriaMetrics，不再生成本地指标文件。
4. **快慢卡分析**：从 Grafana 看板或[本地指标文件](msmonitor_output.md#5-本地指标文件)中找出可疑的 Rank 和 Step，再对比同一通信域内各 Rank 的[时间线](#22-事件时间线trace)，查看算子下发节奏、设备空闲时长和通信耗时的差异。

图中的共享存储是一种部署示例。可将 `--metric-dir` 和 `--trace-dir` 分别指向已挂载的共享目录。如需将文件同步到 OBS 或使用 Agent 分析数据，请另行配置相应工具。

每个节点的 processor 读到任一 rank 的首个完整 step 后，向本节点的训练进程广播一次通信域采集请求。训练进程在后续 step 处理请求并写入当时的通信域信息；停止采集时仍会按原流程落盘最新的通信域信息。

## 2. 监控内容说明

msMonitor 提供指标看板（Metric）和事件时间线（Trace）。通过 Metric 可以从整个作业中找出耗时异常的 Step 和 Rank，再通过 Trace 查看对应 Rank 在该 Step 内的执行过程。两者默认同时启用，也可在启动时使用 `--monitor-target metric` 或 `--monitor-target trace` 单独启用其中一项。

> [!IMPORTANT]
>
> **逐步指标和 Trace 均依赖完整的 MSTX Step 区间。** 使用 PyTorch 原生优化器或其派生类时，训练前设置 `MSMONITOR_USE_DAEMON=1`，TorchNPU 即可在 `optimizer.step()` 执行后自动标记 Step 边界。此时无需手动添加 Step 打点或调用 `torch_npu.profiler.dynamic_profile.step()`。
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

先按步号找到目录，再按文件名末尾的全局 Rank 编号查找 Trace。以作业 `job_1` 的 Rank 0 为例，若本轮从 Step 1 采到 Step 10，查看 Step 3 时可在 `step_1_10` 中查找 `msmonitor_trace_*_0.json.gz`。

| 启动选项 | Trace 路径 |
| --- | --- |
| 默认开启压缩 | `<output-dir>/job_1/trace/step_1_10/msmonitor_trace_<pid>_<timestamp>_0.json.gz` |
| `--compress off` | `<output-dir>/job_1/trace/step_1_10/msmonitor_trace_<pid>_<timestamp>_0.json` |
| `--trace-dir <trace-dir>` | `<trace-dir>/job_1/step_1_10/msmonitor_trace_<pid>_<timestamp>_0.json.gz` |

设置 `--trace-steps-per-file 1` 后，每步单独保存，例如 Step 3 的文件放在 `step_3` 中。若同一 Rank 有多份文件，请按训练进程 PID 和导出时间区分，详见[文件组织与查看方式](msmonitor_output.md#41-文件组织与查看方式)。

若文件已压缩，请先解压，再用 [MindStudio Insight](https://www.hiascend.com/developer/software/mindstudio/document) 或 [Perfetto UI](https://ui.perfetto.dev/) 打开 Chrome Trace JSON，查看事件的先后和重叠关系。时间线中显示的事件取决于[采集配置](#下发采集配置)和实际采集到的数据。已有 [MindStudio DB](msmonitor_output.md#43-mindstudio-db) 文件时，请用 **MindStudio Insight** 打开。

各泳道的含义见[时间线泳道说明](msmonitor_output.md#42-时间线泳道说明)。

![图 5　MindStudio Insight 中多个 Rank 的 Step 1–5 时间线](../figures/msmonitor_insight_trace.png)

<p align="center"><em>图 5　MindStudio Insight 中多个 Rank 的 Step 1–5 时间线</em></p>

## 3. 快速部署

### 1. 部署监控中心（可选）

仅当需要在 Grafana 中查看指标时，才需按[中心部署指南](../install_guide/msmonitor_center.md)部署监控中心。

### 2. 安装 msMonitor

在用户实际运行训练的 Python 环境中，按[安装指南](../install_guide/msmonitor_install_guide.md)安装与 Python 版本和系统架构匹配的 `mindstudio_monitor` wheel。监控进程和训练进程分开部署时，监控进程所在环境也需要安装该 wheel。训练脚本中的打点要求见[Step 识别与自定义打点](msmonitor_output.md#2-step-识别与自定义打点)。

### 3. 启动监控和训练

在训练节点执行以下命令，默认将 Metric 和 Trace 分别保存到 `/data/msmonitor/job-1/metric` 和 `/data/msmonitor/job-1/trace`。

```bash
msmonitor start --output-dir /data/msmonitor --job-id job-1
```

如需改为上报指标并在本地保存 Trace，请改用以下启动命令。示例采用显式鉴权，请替换地址、租户编号和 Token 文件路径。独占部署和共享目录鉴权的填法见[启动服务](#启动服务)。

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

1. 在作业目录中查看[本地指标文件](msmonitor_output.md#5-本地指标文件)和[事件时间线（Trace）](#22-事件时间线trace)。如已启用指标上报，在 Grafana L1 中选择作业和训练时间范围，进入 L2 和 L3 查看明细。
2. 采集结束时，执行[停止采集](#停止采集)写出剩余数据。无需继续采集时再[停止服务](#停止服务)。

## 4. msmonitor 采集命令与输出说明

### 命令用法与采集启动条件

```bash
msmonitor [OPTIONS] [SUBCOMMAND_ARGS]
```

`[OPTIONS]` 为 msmonitor 的可选参数和子命令，请参见[参数说明](#options)；`[SUBCOMMAND_ARGS]` 为对应子命令的参数。

**注意事项**

1. collector 在 Linux 账户主目录下监听 `dynolog_<hostUid>.sock`。`hostUid` 取自 machine-id（`/etc/machine-id`，缺失时回退 `/var/lib/dbus/machine-id`，再缺失才用网卡 MAC），网卡增删、重命名或 bond 调整不影响 socket 名；collector 与训练进程需读到同一份 machine-id。训练进程需能通过相同的绝对路径访问该 socket。容器部署时，可将 collector 放在训练容器内，或让两个容器在相同路径共享 socket 所在目录。同一账户下不要同时启动占用该 socket 的 dynolog daemon。
2. `msmonitor start` 只负责拉起进程，不会开始采集；必须再执行 `msmonitor collect start` 才会向训练进程下发采集配置。
3. 状态目录固定为 `~/.msmonitor`。

<a name="options"></a>

### 参数说明

| 参数名 | 可选/必选 | 说明 |
| --- | --- | --- |
| `start` | 可选 | 拉起 collector 与 processor，不下发采集配置，详细介绍请参见[启动服务](#启动服务)。 |
| `collect start` | 可选 | 向训练进程下发采集配置，详细介绍请参见[下发采集配置](#下发采集配置)。 |
| `collect stop` | 可选 | 停止采集，等待本节点完成解析和文件写入，详细介绍请参见[停止采集](#停止采集)。 |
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
| `--monitor-target` | 可选 | 默认 `trace,metric`，同时导出本地 Trace 和 Metric。可指定 `trace` 或 `metric` 只输出其中一种。指定 `--remote-write-url` 后，Metric 改为远程上报。 |
| `--remote-write-url` | 使用中间节点时必选 | 中间节点（监控中心）接收训练节点上报的 Metric，并通过 Grafana 展示指标。<br/>独占部署填 HTTP(S) 地址（如 `https://[2001:db8::1]:8443`），共享接入填 HTTPS 地址，显式鉴权填含租户路径的完整 HTTPS 写入 URL。训练节点直连监控中心，忽略代理设置。 |
| `--token-file` | 可选 | Remote Write 写入 Token 的文件路径。使用共享接入目录时自动读取，无需指定。 |
| `--ca-file` | 可选 | 私有 CA 的公共证书路径。省略时使用系统信任库。 |
| `-f, --follow` | 可选 | 指定后，`msmonitor start` 执行完不返回，终端实时输出 collector 与 processor 两个子进程的日志；`Ctrl+C` 或在另一终端执行 `msmonitor stop` 都会停止这两个进程。不指定时，`msmonitor start` 执行完立即返回。 |
| `--trace-dir` | 可选 | Trace 导出根目录。未指定时写入 `<output-dir>/<job-id>/trace`，指定后写入 `<trace-dir>/<job-id>`。 |
| `--trace-steps-per-file` | 可选 | Chrome Trace 默认每 `10` 步一份文件。设为 `1` 或 `0` 时逐步导出。 |
| `--trace-keep-files` | 可选 | 每个 Rank 在本次运行中保留的 Trace 文件数，默认 100。设为 0 时不自动清理。 |
| `--metric-dir` | 可选 | [本地指标文件](msmonitor_output.md#5-本地指标文件)的导出根目录。省略时写入 `<output-dir>/<job-id>/metric`，指定后写入 `<metric-dir>/<job-id>`。不能与 `--remote-write-url`、`--token-file` 或 `--ca-file` 同时使用。 |
| `--metric-step-per-file` | 可选 | 本地指标默认每 `10` 步一份文件。取正整数，设为 `1` 时逐步导出。 |
| `--compress` | 可选 | 仅控制 Trace 是否压缩。默认 `on`，使用 gzip 快速压缩（级别固定为 1），文件后缀为 `.json.gz`。设为 `off` 时后缀为 `.json`。本地指标始终保存为未压缩的 JSONL。 |

命令执行后会打印 msmonitor 的 LOGO 和一张结果表格，给出输出目录、日志目录、进程 pid 等关键信息。

团队独占部署时，把启动中心时填写的中心地址原样传给训练侧的 `--remote-write-url`，例如 `http://192.0.2.10:8443`。该模式无需共享目录或 Token。部署命令和连接问题排查见[中心安装指南](../install_guide/msmonitor_center.md#启动中心容器)。

### 使用共享目录接入中心

如果训练环境已按[中心部署指南](../install_guide/msmonitor_center.md#使用共享目录自动接入可选)配置共享接入目录 `/etc/msmonitor/enrollment`，启动时只需在 `--remote-write-url` 中填写中心的 HTTPS 地址。msMonitor 会从共享目录读取指标上报所需的配置和凭据。

```bash
msmonitor start --output-dir /path/to/output --job-id job-1 \
  --remote-write-url https://monitor.example.com:8443
```

### 下发采集配置

以下两种方式任选其一。

**默认采集**。采集 `Marker`、`Communication` 和 `Kernel`，每份原始 JSONL 最多 100,000 行，每个训练进程保留最近 10 份。

```bash
msmonitor collect start
```

**自定义采集**。以下示例只指定 `Kernel`，msMonitor 会自动补充 `Marker`。每份原始 JSONL 最多 5,000 行，每个训练进程保留最近 5 份。

```bash
msmonitor collect start --mspti-activity-kind Kernel \
    --json-rotate-log-lines 5000 --json-rotate-log-files 5
```

`collect start` 的参数如下：

| 参数名 | 可选/必选 | 说明 |
| --- | --- | --- |
| `--mspti-activity-kind` | 可选 | 默认采集 `Marker`、`Communication` 和 `Kernel`。`Marker` 用于识别训练 Step，始终采集。自定义采集类型时，若未指定 `Marker`，系统会自动补充。多个类型用英文逗号分隔，区分大小写。 |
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

`collect stop` 默认等待本节点参与本轮采集的训练进程停止采集。processor 随后重新扫描原始文件，读完尾批，等待各 Rank 完成解析和导出。命令成功返回后，可以复制或上传已启用的本地 Metric 和 Trace 文件。collector 和 processor 保持运行，可继续执行 `msmonitor collect start`。

默认最多等待 300 秒。训练端轮询间隔较长或导出量较大时，可用 `msmonitor collect stop --timeout 600` 将等待时间设为 600 秒。参数取正整数，单位为秒。超时提示会指出正在等待的阶段。若仍有训练进程未确认停止，提示会列出这些进程的 PID。超时后后台仍在处理，请重试 `msmonitor collect stop`。在本轮停止得到最终确认前，`msmonitor collect start` 会被拒绝。

单条记录解析失败或时间戳异常时，processor 跳过该记录并记录错误，继续处理后续数据。等待超时、processor 异常退出或本地导出失败时，命令返回非零退出码。命令成功仅表示刷新完成，数据完整性请结合日志检查。多个 Rank 失败时，命令列出各失败 Rank 及处理阶段。

查看 processor 日志中的 `Process collection summary`，可按 Rank 核对本轮已发布的步数（`published`）和首末步之间的缺步数（`missing`）。`Process missing steps` 指明缺失区间。未归属到 Step 的普通事件分别计入步间或边界外的 `outside_steps` 和收尾时剩余的 `tail`，这两项不代表缺失的 Step 数。

单个 Rank 待分析的原始记录超过 512 MiB 时，processor 优先导出较早的 Step 并保留最近两步。若单步过大或缺少 Step 标记，仍无法释放足够空间，processor 会记录 ERROR，标记受影响的 Step 为不完整，并继续处理后续数据。汇总中的 `reclaims`、`discarded` 和 `incomplete` 分别表示回收次数、丢弃的未归属事件数和不完整的 Step 数。

多机作业需要在各节点执行此命令。启用 Remote Write 时，命令等待本节点的上报任务处理完毕，远端是否接收成功请检查 processor 日志。

### 停止服务

```bash
msmonitor stop
```

`stop` 先向 collector 下发停止配置并回收 collector，再等待 processor 处理完自行退出，最后清理 `~/.msmonitor` 下的运行时状态文件。processor 退出时只能补读已落盘的数据。建议先执行 `msmonitor collect stop`，成功返回后再执行 `msmonitor stop`。要分析某个完整 Step，请等该步执行结束后再停止采集。

### 输出结果文件说明

`collect start` 下发的配置生效后，训练进程开始采集并落盘。不同作业可以共用一个输出根目录。重复使用同一个 `--job-id` 会复用该作业的目录，如需分开保存，请使用新的作业名或输出根目录。

原始 JSONL 每行记录一条事件，本地 Metric 每行记录一个 Step 的指标。作业名中的特殊字符会转义为安全的目录名，例如 `team/train` 对应 `team%2Ftrain`。超长目录名使用摘要，看板仍显示原始作业名。

每个 rank 通过 MSTX 的 `default` 域中名为 `step N` 的区间识别 step，`N` 为数字。Host 和 Device 事件按各自的打点区间归集。step 耗时优先使用 Device 区间，只有 Host 打点时使用 Host 区间。

以全局 Rank 0 为例，默认输出目录如下。

```text
<output-dir>/<job-id>/
├── jsonl/msmonitor_<pid>_<timestamp>_0.jsonl
├── metric/step_1_10/msmonitor_metric_<pid>_<timestamp>_0.jsonl
├── trace/step_1_10/msmonitor_trace_<pid>_<timestamp>_0.json.gz
└── log/
```

Metric 与 Trace 默认从各 Rank 本轮采到的首个正步号起，每 10 步一个目录。中途缺步不改变后续区间，停采时最后一个目录只到实际末步。例如，从 Step 3 采到 Step 15，生成 `step_3_12` 和 `step_13_15`。各 Rank 的首末步不同，目录范围也可能不同。

文件名中的 `<pid>` 与原始 JSONL 文件名中的训练进程 PID 一致。`<timestamp>` 为各自导出时的本地时间，格式为 `YYYYMMDDHHMMSSmmm`（17 位，精确到毫秒）。

指定 `--remote-write-url` 时只上报指标，不生成[本地指标文件](msmonitor_output.md#5-本地指标文件)。

### 日志说明

collector 与 processor 各自输出一份日志，默认写入 `<output-dir>/<job-id>/log`。日志文件名中的 `<timestamp>` 为启动时的本地时间，格式为 `YYYYMMDD-HHMMSS`。每类日志只保留最近 5 份。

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
