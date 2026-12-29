# msMonitor 集群作业级监控交付件说明（beta）

## 1. 交付件概述

msMonitor 将各训练进程（Rank）的事件写入本地 JSONL 文件，默认按迭代（Step）生成指标和时间线。

![训练节点从 JSONL 读取事件，在本地导出 Trace，并将 Metric 上报到监控中心](../figures/msmonitor_output_flow.png)

<p align="center"><em>图 1　训练节点的本地文件与监控中心的指标看板</em>　<a href="../../en/figures/msmonitor_output_flow.png">英文译图</a></p>

- **[逐步指标（Metric）](#5-本地指标文件)**　默认保存为本地 JSONL 文件。指定 `--remote-write-url` 后，指标改为上报到 VictoriaMetrics，可在 [Grafana 看板](#3-指标看板metric)中对比各 Step 和 Rank 的耗时。

- **[事件时间线（Trace）](#4-事件时间线trace)**　每个全局 Rank 独立保存。按步号范围找到对应文件，解压后用 MindStudio Insight 查看单次调用。

<details>
<summary>输出路径与启动选项</summary>

默认情况下，原始 JSONL、Metric 和 Trace 均保存在作业目录 `<output-dir>/<job-id>` 下。

```text
<output-dir>/<job-id>/
├── jsonl/msmonitor_<pid>_<timestamp>_<rank>.jsonl
├── metric/step_1_10/msmonitor_metric_<pid>_<timestamp>_<rank>.jsonl
└── trace/step_1_10/msmonitor_trace_<pid>_<timestamp>_<rank>.json.gz
```

执行 `msmonitor start` 时，可通过 `--monitor-target` 选择输出。

- `--monitor-target metric` 仅生成指标，处理进程仍从原始 JSONL 读取事件。

- `--monitor-target trace` 仅在训练节点导出时间线，无需部署监控中心。

部署与启动命令见[集群作业级监控指南](msmonitor_instruct.md)。

</details>

## 2. Step 识别与自定义打点

### 2.1 自动识别 Step

**Metric 和 Trace 都需要完整的 Step 区间。** msMonitor 通过 MSTX 标记识别每一步的起止时间。

#### 启用自动打点

使用 PyTorch 原生优化器或其派生类时，在启动训练前设置环境变量。

```bash
export MSMONITOR_USE_DAEMON=1
```

TorchNPU 会在 `optimizer.step()` 执行后自动标记 Step 边界。请检查训练脚本和框架代码，避免重复添加 `step N` 区间或手动调用 `torch_npu.profiler.dynamic_profile.step()`。

自定义优化器若未触发上述回调，参见[训练场景使用案例](../best_practices/msmonitor_basic_cases.md)。

#### 断点续训

各 Rank 加载检查点后，在首次执行 `optimizer.step()` 前调用一次 `dp.set_state()`，恢复监控步号。

```python
from torch_npu.profiler import dynamic_profile as dp

dp.set_state({"cur_step": iteration})
```

`iteration` 为**已完成的全局训练步数**，各 Rank 取值一致。梯度累积时按优化器更新次数计步。

<details>
<summary>步号示例与回滚重训</summary>

进程重启后，动态采集默认从 0 计步。`cur_step` 应为非负整数。例如，已完成 1000 步时传入 `1000`。恢复后的第一次优化器回调开启 `step 1001` 区间，下一次回调结束该区间。自动打点模式下无需额外调用 `dp.init()` 或 `dp.step()`。

`dp.set_state()` 只恢复步号。若回滚后要重跑已上报的 Step，建议同时调整以下两项。

- `--job-id`　为本次续训指定新的作业名称，所有节点保持一致，避免看板混入历史数据。

- `--output-dir`　使用新的输出目录，避免与原有 JSONL 和 Trace 文件混用。

</details>

### 2.2 自定义打点

用 `range_start` 和 `range_end` 标记取数、前向计算等阶段的起止位置。同一阶段在不同 Step 中使用相同名称。自定义名称请避开小写 `step` 加空格的前缀。

以取数打点 `dataloader` 为例。

- 在 [Metric](#32-l2打点与通算掩盖监控) 中查看每步的取数次数和平均耗时。

- 在 [Trace](#42-时间线泳道说明) 中查看主机线程上每次取数的起止时间。

<details>
<summary>PyTorch 示例 · 标记取数和前向计算</summary>

示例沿用自动 Step 打点，仅标记 `dataloader` 和 `forward`。假定已设置当前 NPU，`model(batch)` 返回损失。

```python
from contextlib import contextmanager

import torch
import torch_npu


@contextmanager
def mstx_range(name, stream=None):
    range_id = torch_npu.npu.mstx.range_start(name, stream)
    try:
        yield
    finally:
        if range_id:
            torch_npu.npu.mstx.range_end(range_id)


for _ in range(num_steps):
    with mstx_range("dataloader"):
        batch = next(data_iter)

    optimizer.zero_grad()
    with mstx_range("forward", torch.npu.current_stream()):
        loss = model(batch)
    loss.backward()
    optimizer.step()
```

- `dataloader` 不传设备流（Stream），记录主机线程等待 `next(data_iter)` 返回的时间。

- `forward` 传入当前 Stream，同时记录主机侧（Host）的调用耗时和设备侧（Device）的执行区间。两条记录对应同一次调用，耗时不能相加。

Step 标记必须是 `default` 域内的 Host 或 Device 区间，结束时间晚于开始时间。名称由小写 `step`、一个空格和无符号十进制整数构成，例如 `step 1`。

`step warmup` 和 `step 1 forward` 不符合 Step 命名规则，但因使用了保留前缀，也不计入自定义打点耗时。瞬时打点 `mark` 同样不计入耗时。

接口说明见 [range_start](https://www.hiascend.com/document/detail/en/Pytorch/2610/apiref/customapi/docs/en/custom_APIs/torch_npu-npu/torch_npu-npu-mstx-range_start.md) 和 [range_end](https://www.hiascend.com/document/detail/en/Pytorch/2610/apiref/customapi/docs/en/custom_APIs/torch_npu-npu/torch_npu-npu-mstx-range_end.md)。

</details>

## 3. 指标看板（Metric）

在 Grafana 中选择训练作业和时间范围。三个看板分别展示[整步耗时](#31-l1step-耗时监控)、[阶段耗时](#32-l2打点与通算掩盖监控)和[算子耗时](#33-l3并行域与算子监控)。

### 3.1 L1：Step 耗时监控

“Step 耗时”面板按步号显示各 Rank 的平均耗时。勾选 `max_diff` 可查看最慢与最快 Rank 的耗时差。将鼠标移到曲线上，可查看对应的 Rank 和耗时。

![Grafana L1 看板，Step 5 平均耗时下降，最快与最慢 Rank 的耗时差增大](../figures/msmonitor_replay_l1.png)

<p align="center"><em>图 2　Step 耗时与 Rank 间耗时差</em>　<a href="../../en/figures/msmonitor_replay_l1.png">英文译图</a></p>

图 2 中，Step 5 的平均耗时低于 Step 3，但最快与最慢 Rank 之间的差距更大。

- **连续多步**　在“单 Rank 趋势”中对比目标 Rank 与全体均值。

- **单步算子**　选中目标 Step，点击“查看 Step … 的算子分析”进入 L3。

<details>
<summary>上报范围与缺失值</summary>

- 在“最近 Step 上报”中核对步号和上报时间。查看当步数据是否完整时，以实报和应报 Rank 数为准。“节点连接 · Process 心跳”仅反映处理进程的连接状态。

- 各面板只统计上报了当前指标有效值的 Rank。缺报值不补零，`max_diff` 至少需要两个有效 Rank。

</details>

### 3.2 L2：打点与通算掩盖监控

先选择框架通信域和成员 Rank 范围。仅选择域类型时，统计该类型下所有组的成员。指定成员范围后，可单独查看其中一组。

- **自定义打点耗时监控**　按打点名称和来源筛选。例如，查看取数耗时时，选择 `dataloader` 和 `Host`。

- **Overlap Analysis**　选中目标 Step，按空闲时间（`Free`）或未掩盖通信耗时排序。

![Grafana L2 看板，dataloader 平均耗时、计算与通信活动耗时及 Step 3 各 Rank 排名](../figures/msmonitor_replay_l2.png)

<p align="center"><em>图 3　取数耗时、通算掩盖与 Step 3 的 Rank 排名</em>　<a href="../../en/figures/msmonitor_replay_l2.png">英文译图</a></p>

图 3 中，Step 3 的各 Rank 整步耗时接近，但 Rank 0 的空闲时间最长，Rank 1 的未掩盖通信时间最长。

计算与通信同时执行的部分称为已掩盖通信。各区间在 Trace 中的位置见[时间线泳道说明](#42-时间线泳道说明)。

<details>
<summary>聚合方式、跨步归属与通算掩盖</summary>

| 面板 | `mean` | `min` / `max` |
| --- | --- | --- |
| 自定义打点 | 所有 Rank 的总耗时除以总调用次数 | 先计算每个 Rank 的单次平均耗时，再取最小值或最大值 |
| 通算掩盖 | 各 Rank 的耗时等权平均 | 各 Rank 耗时的最小值或最大值 |

同一次调用可能同时产生 Host 和 Device 记录。统计调用次数时，选定其中一种来源，避免重复计数。

| 指标 | 事件跨越多个 Step 时的统计方式 |
| --- | --- |
| L2 自定义打点 | 调用次数和完整耗时只计入打点开始时所在的 Step。 |
| L2 通算掩盖 | 每个 Step 只统计与该步相交的计算和通信区间。 |
| L3 算子 | 调用次数和完整耗时只计入算子开始执行时所在的 Step。 |

通算掩盖按设备计算，同类事件重叠的时间只计一次。同一 Rank 有多个设备时，先对设备取平均。

- 看板中的已掩盖通信 `Communication(Overlapped)` 对应 Trace 的 Overlap Analysis 中 `Computing` 与 `Communication` 两条泳道的重叠区间。Trace 不为它单独绘制泳道。

- 未掩盖通信耗时 = 通信总耗时 − 已掩盖通信耗时。

- Step 耗时 = 计算耗时 + 未掩盖通信耗时 + 空闲时间。

重叠时长占 Step 总时长的比例可从本地 Metric 的 `overlap` 字段或 Remote Write 的 `msmonitor_activity_coverage_ratio{scope="overlap"}` 读取。查看空闲时间前，需确认已同时采集 Kernel 和 Communication。

</details>

### 3.3 L3：并行域与算子监控

1. 在“算子累计耗时趋势”中选择算子，找到累计耗时增加的 Step。算子列表包含当前作业在所选时间窗内的全部算子类型。切换通信域或成员范围时，面板保留已选算子，仅更新趋势图。若所选成员未上报该算子的耗时，图中会提示无样本。

2. 在“域内 Rank 算子耗时对比”中选定该步和通信域，比较各 Rank 的累计耗时。

3. 在“KDE 分布”中选定 Rank、算子和 Stream，查看单次调用的耗时分布。

#### 同名算子的耗时分布

同一个矩阵乘法算子会在多个网络层执行。输入矩阵大小不同，单次耗时可能相差很大。

假设处理小矩阵需要 10 μs，处理大矩阵需要 30 μs。每步调用 100 次，只改变两类调用的比例。

| 迭代 | 小矩阵调用次数 | 大矩阵调用次数 | 单次平均耗时 |
| --- | ---: | ---: | ---: |
| 第一步 | 75 | 25 | 15 μs |
| 第二步 | 50 | 50 | 20 μs |

第二步中，处理大矩阵的次数翻倍。**平均耗时上升，但两类调用各自的耗时不变。**

msMonitor 根据每一步的耗时分布，将耗时相近的调用归为一簇。按簇统计调用次数和耗时，有助于区分调用占比变化和单次执行变慢。

#### Qwen3-1.7B 训练中的 MatMulV2

图 4 取自同一 Rank、同一 Step 和同一 Stream。左图底部的短竖线代表 1,344 次 `MatMulV2` 调用。

![MatMulV2 对数耗时的核密度分布及四个簇的调用次数、累计耗时占比](../figures/msmonitor_matmulv2_kde.png)

<p align="center"><em>图 4　MatMulV2 单次调用耗时分布及各簇占比</em>　<a href="../../en/figures/msmonitor_matmulv2_kde.png">英文译图</a></p>

- **图 4(a)**　核密度估计（KDE）曲线的峰表示调用集中的耗时范围。相邻峰之间的三个谷底对应图中的虚线，将样本分成四簇。

- **图 4(b)**　簇 3 只占调用次数的 **9.75%**，却占累计耗时的 **23.54%**。它的累计耗时与调用次数最多的簇 0 接近。

#### 看板中的分簇结果

图 5 展示同一组样本在 Grafana 中的分簇结果。线段表示各簇的耗时范围，圆点表示中位数（P50）。

![Grafana L3 计算算子 KDE 分布，MatMulV2 四个簇的耗时范围和分位数](../figures/msmonitor_replay_l3_kde.png)

<p align="center"><em>图 5　MatMulV2 各簇的耗时范围与中位数（ms）</em>　<a href="../../en/figures/msmonitor_replay_l3_kde.png">英文译图</a></p>

各步独立分簇，簇编号不对应固定的网络层。比较不同 Step 时，在同一 Stream 上匹配耗时范围相近的簇，再对比调用占比和 P50。

<details>
<summary>样本配置与 KDE 分簇规则</summary>

图 4、图 5 来自 8 卡 Ascend 910B3 的 Qwen3-1.7B SFT 训练（TP=2、PP=2、DP=2）。样本取自 Rank 0、Step 3、Device 0、Stream 47，执行类型为 `KERNEL_AICORE`。

在每个 Rank 的每个 Step 内，msMonitor 按设备、Stream、事件类别、执行类型、算子名称和通信组分组。计算算子名取首个下划线前的部分，通信算子保留全名。

| 环节 | 处理规则 |
| --- | --- |
| 样本筛选 | 仅保留有限且大于 0 的耗时。无有效样本时无簇，1～11 个样本归为一簇。 |
| 密度估计 | 对耗时取自然对数，在最小值到最大值之间取 512 个等距点进行高斯核密度估计。带宽为 1.06 × σ × *n*<sup>−1/5</sup>，其中 σ 为对数耗时的总体标准差，*n* 为有效样本数。 |
| 谷值切分 | 谷底与两侧较低峰的高度差至少为全局峰高的 2%，相邻切分点至少相距半个带宽，每次切分后两侧至少各有 5 个样本。 |
| 簇内统计 | P50、P99 分别为簇内原始耗时的第 50、99 百分位数，按排序后相邻样本线性插值。 |

**簇调用占比 = 簇内调用次数 ÷ 同组原始总调用次数。** 零耗时调用计入分母，但不参与分簇，因此各簇调用占比之和可能小于 100%。

L3 按算子调用起点归属 Step。并发调用的累计耗时可能超过整步耗时。跨步统计规则见 [L2 打点与通算掩盖监控](#32-l2打点与通算掩盖监控)。

分组数或样本数超出预算时，该步不发布算子分布。

</details>

## 4. 事件时间线（Trace）

### 4.1 文件组织与查看方式

Trace 和本地 Metric 按步号区间分目录。每轮采集时，各 Rank 从实际采到的第一个正步号起，默认每 10 步一个区间。Step 0 单独存放在 `step_0`，不参与分组。区间首尾步号相同时，目录名只写一个步号，如 `step_3`。

中途缺步不改变区间边界，停采时仅最后一个区间缩短到实际末步。例如，作业 `job_1` 的 Rank 0 从 Step 3 采到 Step 15 后停止，即使缺少 Step 12，仍生成 `step_3_12` 和 `step_13_15`。文件只包含实际采到的 Step。各 Rank 的首末步不同，目录范围也可能不同。

要查看上例中的 Step 3，进入 `step_3_12`，按全局 Rank 编号查找以 `_0.json.gz` 或 `_0.json` 结尾的 Trace 文件。

| 压缩选项 | 默认路径 | 查看方式 |
| --- | --- | --- |
| `--compress on`（默认） | `<output-dir>/job_1/trace/step_3_12/msmonitor_trace_<pid>_<timestamp>_0.json.gz` | 解压后打开 JSON 文件。 |
| `--compress off` | `<output-dir>/job_1/trace/step_3_12/msmonitor_trace_<pid>_<timestamp>_0.json` | 直接打开 JSON 文件。 |

指定 `--trace-dir` 后，上表中的 `<output-dir>/job_1/trace` 替换为 `<trace-dir>/job_1`。可用 [MindStudio Insight](https://www.hiascend.com/developer/software/mindstudio/document) 或 [Perfetto UI](https://ui.perfetto.dev/) 打开 Chrome Trace JSON。可见的事件和泳道取决于[采集配置](msmonitor_instruct.md#下发采集配置)和实际采集到的数据。

**文件名与重复运行**　Trace 和本地 Metric 文件名中的 `<pid>` 是原始 JSONL 文件名中的训练进程 PID，`<timestamp>` 是该文件导出时的本地时间，格式为 `YYYYMMDDHHMMSSmmm`（17 位，精确到毫秒），`<rank>` 是全局 Rank 编号。重启后若同一 Rank 再次导出相同步号的文件，可按 PID 和导出时间区分。遇到同名文件时，processor 不会覆盖已有文件。

<details>
<summary>Trace 分文件与保留规则</summary>

每个 Rank 独立写出 Trace，无需等待其他 Rank。每份文件默认最多包含 10 个 Step。`--trace-steps-per-file` 设为 `1` 或 `0` 时，每个 Step 单独生成一份文件，如 `step_1/msmonitor_trace_<pid>_<timestamp>_0.json.gz`。

若内存紧张，建议保留默认的 gzip 压缩（`--compress on`），并减小 `--trace-steps-per-file`，以减少每次导出的数据量。

同时导出 Trace 和 Metric 时，如果某个 Rank 的 Trace 导出失败，processor 会记录错误并停用该 Rank 的 Trace，尚未写出的 Trace 会被丢弃。只要 Metric 输出正常，该 Rank 仍会继续写入或上报指标。重建该 Rank 的处理线程时会重新尝试导出 Trace。

`--trace-keep-files` 默认让每个 Rank 保留本次运行最近写入的 100 份 Trace。设为 `0` 时不自动清理。

保留份数相同时，按单步分文件会缩短可回溯的步数范围。本地 Trace 清理后，Grafana 中仍可能查到对应的历史指标。

执行 `msmonitor collect stop` 后，命令会等待本节点各 Rank 完成解析和文件写入。成功返回后即可读取、复制或上传本地文件。若由训练平台或外部工具将导出文件同步到 OBS 等存储，请在同步完成后再读取远端文件。若命令超时，请按[停止采集](msmonitor_instruct.md#停止采集)中的说明重试。

确认训练端停写后，processor 会解析末尾缺少换行符的完整 JSON。尾行残缺时，processor 等待补写。若静默期结束后仍不完整，processor 记录错误并导出已读到的有效数据，将尚未确认完成的 Step 标记为 `complete=false`。单条记录损坏不会导致 `msmonitor collect stop` 失败。

</details>

### 4.2 时间线泳道说明

MindStudio Insight 将各类事件分行显示，每一行称为一条泳道。各泳道共用时间轴，色块的宽度表示持续时间。上下对齐的色块表示同一时段内的活动。

#### 主机线程、设备流和通信组

![Rank 0 的时间线，依次展示主机线程、设备流、通信和通算掩盖泳道](../figures/msmonitor_trace_rank0_steps.png)

<p align="center"><em>图 6　Rank 0 的 Step 1～5 时间线</em></p>

| 分组 | 图中泳道 | 展示内容 |
| --- | --- | --- |
| Process | `Thread 184` | 主机线程上的 `dataloader` 取数区间。 |
| Process | `Thread 374` | 主机侧（Host）的 Step 区间。 |
| Ascend Hardware | `Stream 47`、`Stream 93` | 同一流的算子与设备侧 MSTX 标记共用泳道，标记的域保留在 `args.domain`。 |
| Communication | 按通信组展开 | 每个通信组内的单次通信事件。 |

图 6 中，主机侧和设备侧各有一条 Step 泳道。两侧按各自的边界归集事件，整步耗时取设备侧区间长度。仅一侧有标记时，使用该侧边界。

通信泳道按通信域编号（`args.commName`）分组。可用该编号在 `metadata.groups` 中查询框架通信域名称。尚未获取映射时省略 `groups`。

| 通信域编号 | 框架通信域名称 | Trace 泳道名 |
| --- | --- | --- |
| `group_name_0` | `tp` | `tp:Group group_name_0 Communication` |
| `group_name_0` | 未获取 | `Group group_name_0 Communication` |
| 缺失、为空或为 `N/A` | 无法匹配 | `Communication` |

部分查看器会在泳道名后追加进程或线程编号。

#### 通算掩盖（Overlap Analysis）

同一设备在同一 Step 内既有计算区间又有通信区间时，才生成这组泳道及对应的重叠、未掩盖通信和空闲占比。仅采集其中一类配合 `Marker` 时，仍保留 Step、原始事件和已采集类型的统计。

Communication 分组按通信组展示单次事件。Overlap Analysis 下的同名泳道汇总本设备所有通信组的活动，重叠的时间只计一次。

![Step 3 局部时间线，展示线程、设备流和 Overlap Analysis 的四条泳道](../figures/msmonitor_trace_step3_dataloader.png)

<p align="center"><em>图 7　Step 3 的局部时间线</em></p>

| 泳道 | 展示内容 |
| --- | --- |
| Computing | 至少有一个计算算子在执行。 |
| Communication | 至少有一个通信算子在执行，包含与计算重叠的部分。 |
| Communication(Not Overlapped) | 通信正在执行，且未与计算重叠。 |
| Free | Step 标记范围内，既无计算也无通信的时段，包括首个活动之前和最后一个活动之后的空闲时间。 |

msMonitor 以 Step 标记为界，仅观测到计算或通信时不输出 Free。msprof 以设备任务的起止时间为界，必要时按计算和通信区间扩展范围，即使只观测到一类活动也可能输出 Free。统计范围或采集项不一致时，两者的 Free 时长不能直接比较。

### 4.3 MindStudio DB

当前 `msmonitor start` 仅导出 Chrome Trace JSON，暂不支持直接导出 MindStudio DB。

已有 `.db` 文件时，请用 [MindStudio Insight](https://www.hiascend.com/doc_center/source/en/mindstudio/830/GUI_baseddevelopmenttool/MindStudioInsight/Insight_userguide_0032.html) 导入并查看时间线。

## 5. 本地指标文件

默认将指标保存到 `<output-dir>/<job-id>/metric`。指定 `--metric-dir` 后，保存到 `<metric-dir>/<job-id>`。指定 `--remote-write-url` 时只上报指标，不生成本地指标文件。

每个全局 Rank 独立导出指标，每个 Step 对应一行 JSONL。`--metric-step-per-file` 指定每个区间的步数，设为 `1` 可逐步导出。处理到区间末步、进入下一区间或停止采集时，写出当前区间已有的记录。指标始终不压缩，`--compress` 仅控制 Trace。

以作业 `job_1` 的 Rank 0 按默认配置从 Step 1 采集到 Step 23 后停止为例。

| 实际采集的 Step | 指标文件路径 |
| --- | --- |
| 1～10 | `<output-dir>/job_1/metric/step_1_10/msmonitor_metric_<pid>_<timestamp>_0.jsonl` |
| 11～20 | `<output-dir>/job_1/metric/step_11_20/msmonitor_metric_<pid>_<timestamp>_0.jsonl` |
| 21～23 | `<output-dir>/job_1/metric/step_21_23/msmonitor_metric_<pid>_<timestamp>_0.jsonl` |

要查看上例中 Rank 0 的 Step 22，请在 `step_21_23` 中查找 `msmonitor_metric_*_0.jsonl`，再读取 `step` 为 `22` 的记录。若希望 Metric 和 Trace 的目录范围一致，请为两者设置相同的分文件步数。

本地指标文件名中 `<pid>`、`<timestamp>` 和 `<rank>` 的含义及重名处理规则见[文件组织与查看方式](#41-文件组织与查看方式)。

`msmonitor collect stop` 成功返回后即可读取各 Rank 的最后一批指标。直接关闭服务时，未确认完成的 Step 标记为 `complete=false`。若 processor 异常退出，内存中尚未写出的指标可能丢失。

| 字段 | 含义 |
| --- | --- |
| `start_ns`、`end_ns`、`duration_seconds` | Step 起止时间戳（纳秒）和耗时（秒）。 |
| `complete`、`valid` | Step 是否完整、算子统计是否有效。完整的 Step 统计全部算子分组和样本。Step 不完整时，`valid` 为 `false`，两个算子数组均为空。 |
| `activity_ratios` | 各设备在本 Step 内的活动时长占比，取值范围为 0～1。 |
| `ranges` | 自定义打点的来源、名称、调用次数和耗时。 |
| `kernels` | 计算算子，按设备、流、算子类型（`type`）和名称统计。 |
| `communications` | 通信算子，按设备、流、通信域（`comm_group`）和名称统计。 |
| `groups` | 当前 Rank 所属的通信域编号与框架通信域名称的映射。获取后每个 Step 都写入最新已知映射，之前的行不回填。 |
| `groups_timestamp_ms` | 上述映射最近一次变更时的采集时间（毫秒）。缺少采集时间时用 processor 观察到该映射的时间。尚未获取映射时，两个字段均省略。 |

两类算子均记录调用次数、耗时统计和 KDE 分簇结果（`clusters`）。跨步调用只在开始的 Step 计一次，各步的活动占比只计算与该步重叠的区间。

**活动占比** 按设备分别统计，分母为该 Step 的总时长。缺失的占比字段不能按 0 处理。

| `activity_ratios` 字段 | 对应的 Trace 泳道或区间 |
| --- | --- |
| `computing` | Computing |
| `communication` | Communication |
| `communication_not_overlapped` | Communication(Not Overlapped) |
| `free` | Free |
| `overlap` | Computing 和 Communication 的交集。两者均有活动但没有交集时为 0。 |

仅观测到计算或通信时，只写入对应的占比。两类活动都未观测到时，省略该设备。所有设备均无活动时，`activity_ratios` 为空数组，仍保留 Step 和自定义打点。
