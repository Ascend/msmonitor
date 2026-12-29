# Grafana 查询性能测试

在本目录执行命令。`run.sh` 支持演示、独立接口计时、Chromium 首屏测试和新旧后端对照。每次运行会创建一个隔离的 Center 容器，自动生成并导入数据，无需训练作业或已有数据卷。默认的 `--backend current` 只挂载工作区的查询后端和入口脚本，面板插件及 Grafana 启动配置仍来自镜像。只改查询后端时可以复用旧镜像。验证 L3 通信域切换或代理超时时，请先用当前代码构建带 Grafana 的 Center 镜像，再用 `--backend image` 测试。

## 一键运行

需要 Linux、Bash、Python 3、curl、Docker 和带相应 Grafana 看板的 Center 镜像。容器仅绑定回环地址，使用测试镜像的默认 admin 账号和密码。演示和仅接口测试不需要 Node.js。

```bash
export CENTER_IMAGE=msmonitor-center:master-c22938a69d73

# 16 卡历史数据及持续心跳，打开打印的三个链接，Ctrl+C 停止并清理
bash run.sh --mode demo --level all --ranks 16 --steps 100

# 只测独立接口，每组默认 3 轮
bash run.sh --level l2 --ranks 10240 --steps 100 --pages 0
bash run.sh --level l3 --ranks 10240 --steps 100 --pages 0

# 浏览器测试额外依赖，已配置 Playwright 时可跳过安装
D=$(mktemp -d)
export NODE_PATH="$D/node_modules" PLAYWRIGHT_BROWSERS_PATH="$D/browsers"
npm install --prefix "$D" --ignore-scripts playwright-core@1.55.0
node "$NODE_PATH/playwright-core/cli.js" install chromium --only-shell

# 同一作业依次测三个看板，每档 1 轮独立接口，每个看板 1 轮首屏
bash run.sh --mode performance --level all --ranks '16 10240' --steps 100 --runs 1 --pages 1

# 从当前代码构建完整镜像，包含面板插件和代理配置
image="msmonitor-center:bench-$(git rev-parse --short HEAD)"
bash ../../../deploy/center/build_image.sh "$image" visualization

# 从头生成 10 万卡数据，5 秒一步，180 步，接口和看板各测 1 轮
bash run.sh --image "$image" --backend image --level all --ranks 100000 \
    --period-ms 5000 --steps 180 --runs 1 --pages 1
```

| `--level` | 生成的数据 | 通过 Grafana 代理独立计时的接口 |
|---|---|---|
| `l1`（默认） | Step、迭代耗时、有效性和时间边界 | `overview` |
| `l2` | Step、通信域、Host 和 Device Range、五项活动覆盖率 | `groups`、`ranges`、`coverage-duration`、`coverage-ranks` |
| `l3` | Step、通信域、两类算子的分流统计和 KDE 分簇 | `groups`、`operator-trend-options`、`operator-rank-options`、`operator-ranks`、两类各自的 `operator-trends`、`kde-options`、`kde` |
| `all` | 三层共用一份 Step 和通信域数据 | 以上 14 组，公共接口只测一次 |

每个 Rank 属于一个节点内的 TP 组和一个跨节点的 DP 组。L2 生成 dataloader、forward 和 backward。L3 生成 MatMulV2、FlashAttentionScore、hcom_allReduce_ 和 hcom_reduceScatter_，合计 6 个算子与流的组合，每个组合有两个分簇。Rank 表使用最后一步，趋势覆盖所有步骤，KDE 使用最后一步的 Rank 0。合成数据便于复现，不同于下文保留 59 种算子的历史作业回放，两者耗时不可直接对比。

默认端口 28300，可用 `--port` 修改。脚本默认不设置 Docker CPU 或内存配额。可单独设置 `BENCH_CPUS` 和 `BENCH_MEMORY`。旧版脚本默认将 CPU 配额设为 `nproc` 与 12 的较小值，内存限制为 32 GiB。当 `nproc` 不小于 12 时，可用 `BENCH_CPUS=12 BENCH_MEMORY=32g` 复现旧版默认限制。当前查询后端根据可用 CPU 和内存自动确定聚合进程数上限。

独立接口的网络超时 `BENCH_API_TIMEOUT` 默认为 210 秒，浏览器的单页等待预算 `BENCH_PAGE_TIMEOUT` 默认为 300 秒。两者均以正整数秒设置，可在命令前加 `BENCH_API_TIMEOUT=240 BENCH_PAGE_TIMEOUT=360` 覆盖。当前镜像的 Grafana 代理默认等待响应头 180 秒。客户端超时只控制等待时间，性能是否达标需根据报告中的实际耗时另行判断。

默认每步 12292 毫秒，可用 `--period-ms` 修改。性能模式默认依次生成 128、1024、2048、2049、4096、8192、10240 卡作业，每档一个作业，共用本轮空容器。建议先用 `--ranks 16` 试跑。10,240 卡、100 步的 `all` 作业含 1,392,640 条时序和 137,236,480 个样本，导入和回读需要几分钟。

### 如何看结果

脚本在计时前按每批最多 256 个 Rank 导入和回读全部时序，最多使用 4 个并行进程，核对每个标签组合的样本数。浏览器导航前单独补三轮心跳，计时期间停止写入。每档默认 3 轮独立接口和每个所选看板 1 轮首屏。`--pages 0` 跳过浏览器。首屏计时从导航开始，到所需面板渲染完成，页面内各接口并发执行。

- L1 检查 Step 趋势、单 Rank 趋势、最近上报及节点在线数。
- L2 等待两张图、Rank 表和渐进查询完成。渐进查询从首次请求计至最终完整响应，检查每步的 Range 名称、覆盖字段和实报 Rank 数。
- L3 记录 Step 选择器和默认 Rank 的查询耗时，等待两张算子趋势图、Rank 图和两类 KDE 组件，检查计算与通信算子、实报 Rank 数、流、簇数量和调用次数。L2 和 L3 均等待通信域响应完整返回后再结束首屏计时，并校验通信域成员和 Rank 表首页的各项耗时。

输出目录为 `runs/<版本>-<随机编号>/`。查看 `report.md` 中各项的有效轮次和耗时中位数。请求失败、缺失或数据不完整时脚本返回非零，失败样本不计入中位数。`api.jsonl` 和 `pages.jsonl` 保留请求与页面明细，`jobs.jsonl` 和 `readback.jsonl` 分别记录造数清单和回读数量。`environment.txt` 记录镜像 ID、资源配额、后端模式、查询代码及容器内 `module.js` 和 `visualization.py` 的 SHA-256、客户端等待时间和 Grafana 实际代理超时。旧镜像中无法读取的文件标记为 `unavailable`，无法获取的代理超时标记为 `unknown`。退出时脚本停止并删除本轮容器。

## 新旧后端对比

```bash
end=$(($(date +%s%3N) - 120000))
args=(--level all --ranks 1024 --steps 100 --end "$end")
bash run.sh --backend image "${args[@]}"
bash run.sh --backend current "${args[@]}"
# 将两个目录替换为上方命令输出的实际路径
python3 compare.py runs/image-XXXXXXXX runs/current-XXXXXXXX
```

`image` 使用镜像内置后端，`current` 只读挂载工作区后端。两次使用同一个镜像、层级、种子和绝对时间。查询结束点逐轮移动 1 毫秒，避开完全相同的结果缓存，历史分片仍可复用。历史窗口距当前至少两分钟，避免触发近实时增量复用。请保持时间在数据库保留期和 recent 查询的近 7 天内。对比脚本要求造数清单、有效轮次和所有独立接口的首轮结果一致，浮点数允许微小误差。

## 离线生成

仅需 Python 3 标准库。默认 16 卡、每节点 8 卡、100 步、3 轮心跳。每步从共同起点开始，各 Rank 提前 0～5% 完成并等待下一步，结束时间精度为毫秒。相同参数和固定结束时间可复现。每个 Rank 的每项指标按最多 500 步一行生成。

```bash
python3 generate.py --level all --ranks 10240 --steps 100 --beats 0 --dry-run
python3 generate.py --level l3 --job example --end 1797337440000 --output /tmp/l3.jsonl
python3 generate.py --help
python3 -m unittest test_synthetic test_query_bench test_levels
```

默认将 VictoriaMetrics JSON Lines 数据写入标准输出，清单写入标准错误。只有显式传入 `--import-local` 才向所在环境的本机 vminsert 租户 10 导入，限隔离测试容器内使用。

## L1 性能目标

2026-12-14 确认，适用于 L1 Step 耗时看板。各接口的常规请求耗时从浏览器发出请求算到完整收到响应。各接口分别统计 P95，目标均为 **≤ 10 秒**。

| 接口 | 功能 | 常规耗时目标 |
|---|---|---:|
| `overview` | Step 耗时 | ≤ 5 秒 |
| `rank-trend` | 单 Rank 趋势 | ≤ 5 秒 |
| `recent` | 最近 Step 上报 | ≤ 1 秒 |
| `nodes` | 节点心跳 | ≤ 1 秒 |

| 页面操作 | 计时范围 | 耗时目标 |
|---|---|---:|
| 首次加载 | 从打开已选作业的 L1 看板到四个面板均完成有效数据渲染 | ≤ 10 秒 |
| 自动刷新 | 从全局刷新触发到本轮相关面板均完成数据更新 | ≤ 10 秒 |

按卡数、查询窗口和写入场景分别记录结果。超时、报错或仅保留旧数据的面板均记为失败。默认三轮测试仅用于快速回归，样本不足以验收 P95。

## 使用已有作业对照 L2 和 L3 查询

`query_bench.py` 只读取隔离测试中心内已有的静态作业。作业需包含连续 Step、Range、覆盖率及两类算子数据，所选算子在每一步都应由全部 Rank 上报。如需自行造数，可在演示模式中选择 `--level all`，使用清单中的时间窗、作业名和步数。

在本目录运行以下命令。将容器名、作业名、闭区间起止时间（Unix 毫秒）、卡数、步数、最后一个 Step 和实际算子名换成测试数据对应的值。

```bash
container=msmonitor-bench
docker cp query_bench.py "$container:/tmp/query_bench.py"
docker exec -e PYTHONPATH=/app "$container" python /tmp/query_bench.py \
  --job full --start 1797679765985 --end 1797680491213 \
  --ranks 10240 --steps 59 --last 59 \
  --kernel MatMulV2 --communication hcom_allReduce_ --native
```

每行记录一组查询。数组中两个数依次为本次测试的第一次调用和立即重复调用耗时，单位为秒。首次调用前数据库或服务可能已有缓存。脚本检查 Step、各步 Rank 数、单步表总数、首页长度和算子存在性。对 Rank 表首页的每一行，L2 检查计算、通信、重叠、未掩盖通信及空闲五项时长，L3 检查指定计算和通信算子的耗时。各项均须为有限的非负数，允许为零。

启用 `--native` 还会比较 Python 和 HTTP 返回值，浮点数相对容差为 `1e-10`，绝对容差为 `1e-9`。旧版中心不支持 Python 接口，去掉 `--native` 即可只测 HTTP。

### 10,240 Rank 实测记录

在 ARM64 中心容器上限制 12 核、32 GiB 内存，VictoriaMetrics 数据目录使用 tmpfs。将 8 Rank 作业按 8 卡一组扩展至 10,240 Rank，保留 59 个 Step、52 种计算算子和 7 种通信算子。共导入 609,642,240 个样本。停止写入后使用同一数据库、同一 Grafana 镜像、单个本地 Chromium 客户端（1920 × 2160）依次打开以下页面。每次切换查询版本都重启查询进程，保留数据库缓存。

| 从导航到页面就绪 | 原版 b72089b，预热后 | 公共查询版，预热后 |
| --- | ---: | ---: |
| L2 最近 10 步 | 5.40 s | 4.48 s |
| L2 全部 59 步 | 8.74 s | 6.94 s |
| L3 第 59 步，单步窗口 | 算子选项约 30 s 后返回 502 | 5.42 s |
| L3 第 59 步，59 步窗口 | 两条算子趋势约 30 s 后返回 502 | 7.42 s |

原版刚导入数据后的前两次 L2 导航分别为 7.79 s、10.03 s，单步 L3 同样超时。公共查询版第一轮分别为 4.81 s、7.10 s、6.68 s、8.08 s。L2 等待两张图、Rank 表和渐进请求完成，L3 等待两张趋势图、Rank 图和两类分布组件。预热后公共查询版的 Python 进程 RSS 合计采样峰值约 899 MiB，采样间隔 0.5 秒，包含重复计算的共享内存页。这些是静态回放的单次观测，不能代表真实万卡集群持续写入或多用户并发下的 P95。

另一次测试重启了查询进程，让一个本地 HTTP 客户端按顺序执行上述七组查询，同时打开 59 步的 L2 和 L3 页面。两端的时间窗相差 1 毫秒，历史分片仍可复用。两页分别用时 7.68 s 和 9.26 s，两个 Rank 表的总数均为 10,240。

单独运行 `query_bench.py --native` 时，HTTP 和 Python 两个实例各自持有缓存。下表列出 59 步窗口的首次调用耗时，单位为秒。每组先测 HTTP 再测 Python，数据库缓存可能对后一次调用有利。这些数字用于比较两种接入方式，不能直接推算 Python 函数本身的开销。

| 查询 | 本地 HTTP | Python |
| --- | ---: | ---: |
| Range | 2.09 | 2.10 |
| 覆盖时长 | 3.35 | 3.39 |
| 覆盖率 Rank 表 | 0.56 | 0.61 |
| 第 59 步算子选项 | 0.16 | 0.14 |
| 算子 Rank 表 | 0.97 | 0.93 |
| MatMulV2 趋势 | 1.14 | 1.20 |
| hcom_allReduce_ 趋势 | 3.29 | 3.21 |

在上述作业上，运行浏览器前可使用下面的清单格式。沿用前文的 Playwright 环境变量，按实际情况设置 Grafana 端口。`PAGE_RUN` 控制历史窗口的毫秒偏移量。该样本平均步长为 12,292 毫秒。

```bash
mkdir -p runs
printf '%s\n' '{"job":"full","last":59,"end":1797680486113}' > runs/l23-jobs.jsonl
GRAFANA_PORT=28300 PAGE_RUN=100 node browser.cjs runs/l23-jobs.jsonl \
  full/10/l2,full/59/l2,full/1/l3,full/59/l3
```
