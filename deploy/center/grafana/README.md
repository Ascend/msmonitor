# MSMonitor Grafana 看板（beta）

Grafana 随监控中心部署。首次使用请按[中心安装指南](../../../docs/zh/install_guide/msmonitor_center.md)启动容器。多租户部署需在启动时用 `MSMONITOR_GRAFANA_TENANT` 指定看板要查看的租户 ID。

三个看板的聚合查询由[中心公共查询服务](../query/README.md)提供。分析程序可直接调用 Python 接口，也可通过中心容器内的 HTTP 接口复用看板的聚合缓存和工作进程。

## 登录和查看训练作业

1. 在中心服务器上打开 [L1 Step 耗时](http://localhost:3000/d/msmonitor-l1)。从个人电脑访问时，先在电脑上运行以下命令并保持终端打开。若中心映射了其他宿主机端口，请替换命令中最右侧的 `3000`。

   ```bash
   ssh -N -L 3000:127.0.0.1:3000 用户名@中心服务器IP
   ```

2. 使用账号 `admin` 登录。独占部署的初始密码为 `admin`。鉴权部署在中心服务器执行 `cat "$HOME/msmonitor-center/config/grafana-admin-password"` 查看初始密码。复用数据卷时请使用原密码。
3. 选择训练作业名称和覆盖训练的时间范围。多节点训练的所有节点使用同一个 `--job-id`，需要分开查看的训练使用不同的名称。三个看板的操作见[集群作业级监控指南](../../../docs/zh/user_guide/msmonitor_instruct.md#2-监控内容说明)。

## 故障排查

- **页面打不开**。核对宿主机端口和 SSH 转发，在中心服务器运行下面的命令检查 Grafana 和看板查询服务。使用自定义容器名时请替换 `msmonitor-center`。

  ```bash
  docker exec msmonitor-center python /app/center.py visualization-healthcheck
  ```

- **能登录但没有训练数据**。先选覆盖训练的时间范围，再选作业名。如果列表中没有该作业，核对训练节点的 `--job-id`，确认 `--monitor-target` 包含 `metric`，且 `--remote-write-url` 指向看板所在中心和租户。

<details>
<summary>接入自定义上报状态指标（可选）</summary>

启动中心时可用 `MSMONITOR_EXPECTED_RANKS_METRIC` 指定应报 Rank 数指标，`MSMONITOR_RECEIVED_TIMESTAMP_METRIC` 指定接收时间指标（Unix 秒），`MSMONITOR_RUN_STATUS_METRIC` 指定作业状态指标（0 已结束、1 运行中、2 失败）。这些指标通过 `job_name` 关联作业。`MSMONITOR_REPORT_WAIT_SECONDS` 可设置等待其余 Rank 上报的秒数。

</details>
