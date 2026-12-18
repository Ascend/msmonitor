# Grafana 独立 L1 模拟与测试

工具支持纯 Python 造数、L1 演示、静态卡数扩展及新旧后端对照。在本目录执行命令。

## 离线生成

仅需 Python 3 标准库。默认 16 卡、每节点 8 卡、100 步、3 轮心跳。每步从共同起点开始，各 Rank 提前 0～5% 完成并等待下一步，结束时间精度为毫秒。相同参数和固定结束时间可复现。每个 Rank 的每项指标按最多 500 步一行生成。

```bash
python3 generate.py --ranks 10240 --steps 100 --dry-run
python3 generate.py --job example --end 1797337440000 --output /tmp/l1.jsonl
python3 generate.py --help
python3 -m unittest test_synthetic
```

默认将数据写入标准输出，清单写入标准错误。只有显式传入 `--import-local` 才向所在环境的本机 vminsert 租户 10 导入，限隔离测试容器内使用。

## 一键运行

需要 Linux、Bash、Python 3、curl、Docker 和带 Grafana 的 Center 镜像。容器仅绑定回环地址，使用测试镜像的默认 admin 账号和密码。默认加载工作区查询后端。演示和仅接口测试不需要 Node.js。

```bash
export CENTER_IMAGE=msmonitor-center:master-c22938a69d73

# 16 卡历史数据及持续心跳，打开打印的链接，Ctrl+C 停止并清理
bash run.sh --mode demo

# 仅接口，默认 7 档卡数，每档 100 步、3 轮
bash run.sh --pages 0

# 浏览器测试额外依赖，已配置 Playwright 时可跳过安装
D=$(mktemp -d)
export NODE_PATH="$D/node_modules" PLAYWRIGHT_BROWSERS_PATH="$D/browsers"
npm install --prefix "$D" --ignore-scripts playwright-core@1.55.0
node "$NODE_PATH/playwright-core/cli.js" install chromium --only-shell

# 默认测试三轮单独 overview 和一轮首屏，页面同时测四个接口
bash run.sh --mode performance --scenario scale --level l1
bash run.sh --ranks 10240 --steps 100 --runs 1 --pages 3
```

默认端口 28300，可用 `--port` 修改。默认 CPU 配额取本机可用核数和 12 的较小值，内存上限 32 GiB，可通过 `BENCH_CPUS`、`BENCH_MEMORY` 覆盖。用 `--ranks '128 1024 2049'` 指定卡数序列。每档一个作业，共用本轮空容器。脚本退出时停止并删除本轮容器，报告保存在打印的 `runs/<版本>-<随机编号>/report.md`。原始记录包括镜像、后端校验和、参数、回读数量、接口及首屏明细。校验失败返回非零。

## 新旧后端对比

```bash
end=$(($(date +%s%3N) - 120000))
bash run.sh --backend image --end "$end"
bash run.sh --backend current --end "$end"
# 将两个目录替换为上方命令输出的实际路径
python3 compare.py runs/image-XXXXXXXX runs/current-XXXXXXXX
```

`image` 使用镜像内置后端，`current` 只读挂载工作区后端。两次使用同一个镜像、种子和绝对时间。查询结束点逐轮移动 1 毫秒，避开相同结果缓存。历史窗口距当前至少两分钟，避免触发近实时增量复用。请保持时间在数据库保留期和 recent 查询的近 7 天内。计时前回读全部 Step 序列，导航前单独补三轮心跳，计时期间停止写入。对比脚本要求两组清单和首轮逐步聚合结果一致，并拒绝无效样本。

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
