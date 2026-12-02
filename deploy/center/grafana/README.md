# MSMonitor Grafana 看板（beta）

统一镜像已包含 Grafana。首次部署请按[中心安装指南](../../../docs/zh/install_guide/msmonitor_center.md)启动容器。单租户部署自动选中该租户，多租户部署在启动中心时选择看板展示的租户。

## 登录和查看训练作业

1. 独占部署首次登录使用默认密码 `admin`。鉴权部署在中心服务器执行 `cat "$HOME/msmonitor-center/config/grafana-admin-password"` 查看初始密码。沿用已有数据卷时，使用原来的 Grafana 密码。
2. 在中心服务器可直接打开看板。从个人电脑访问时，在个人电脑执行下面的 SSH 命令并保持终端打开。如果修改了 Grafana 的宿主机端口，将命令中最右侧的 `3000` 换成实际端口。
3. 打开 [L1 step 耗时分析](http://localhost:3000/d/msmonitor-l1)，使用账号 `admin` 登录，选择训练作业、运行批次和覆盖该次训练的时间范围。

```bash
ssh -N -L 3000:127.0.0.1:3000 用户名@中心服务器IP
```

### 看板故障与健康检查

启用看板时，启动器会校验 Grafana 配置，并等待 Grafana 和看板摘要服务首次就绪。配置错误、进程提前退出或等待超时会使容器启动失败。首次就绪后，退出的看板进程会独立重启，中心仍可接收上报。连续失败时重试间隔从 5 秒逐步增加到 60 秒，并记录失败次数。

Docker 健康检查监控中心服务。可用以下命令单独检查两个看板组件。输出包含各组件的健康状态，任一组件不可用时返回退出码 1。

```bash
docker exec msmonitor-center python /app/center.py visualization-healthcheck
```

## 生产指标接入

Step 对齐使用同一次运行、同一 Rank 和相同的 TSDB 样本时间戳。L3 使用 `msmonitor_operator_step_id` 验证算子对应的 Step。并行域成员快照通过 `job_name` 和 `run_id` 关联到运行。通算掩盖先在同一 Rank 内平均有效设备样本，再对 Rank 等权平均。

需要显示 L1 缺报和实时上报状态时，可以配置以下环境变量。指标均带 `job_name` 和 `run_id`。

| 环境变量 | 指标口径 |
| --- | --- |
| `MSMONITOR_EXPECTED_RANKS_METRIC` | 每步应报 Rank 数。通过 `step` 标签指定 Step，或以与 `rank="all"` 的 `msmonitor_step_index` 相同的样本时间戳关联。 |
| `MSMONITOR_RECEIVED_TIMESTAMP_METRIC` | 接收端收到 Step 耗时的 Unix 秒时间戳。具体 Rank 的记录与其 Step 样本同时间戳，运行级记录可以带 `step` 标签。 |
| `MSMONITOR_RUN_STATUS_METRIC` | 每次运行的状态 gauge，`0` 已结束、`1` 运行中、`2` 失败。 |
| `MSMONITOR_REPORT_WAIT_SECONDS` | 从该步最早接收时间开始计算的等待秒数。 |

单卡通信图使用同一步的 Stream 级通信算子耗时。选择具体通信算子类型后，按该类型重新计算各 Rank 的累计耗时和实报 Rank 的中位数。切换 Top N 只改变展示的条数。

运行统计逻辑的回归测试。

```bash
python3 -B -m unittest discover -s deploy/center/grafana/backend -p 'test_*.py'
```
