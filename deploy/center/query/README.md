# 中心公共查询

Grafana 和分析程序都可以使用 `QueryService`。服务通过中心的只读代理访问 VictoriaMetrics，按样本时间对齐 Step、Rank 和算子。训练侧继续通过 Remote Write 上报指标。查询过程中读取的原始序列只在内存中参与计算，不生成新的时序库或结果文件。

## 选择调用方式

- 与看板共用中心服务的独立 Agent 建议访问 `http://127.0.0.1:19103/summary/`。同一服务实例可以合并相同的并发查询，共享聚合结果缓存和进程池。
- 在 Python 进程内直接使用 `QueryService` 也可以复用全部计算逻辑，调用时无需访问 19103。每个实例拥有自己的缓存和进程池，建议每个租户长期复用一个实例。请将返回值视为只读，需要改写时先复制。

以上地址均为中心容器网络命名空间内的回环地址。19103 仅供受信任的本地客户端使用，19104 是绑定指定租户的指标读取代理。不要将它们映射到外网。浏览器沿用 Grafana 登录和数据源代理。中心对外的 8443 端口不提供 `/summary/`。

## 启动和检查

查询服务在首次并行查询时根据 CPU 亲和性、cgroup CPU 配额和内存预算确定聚合进程池上限。内存预算取物理内存和 cgroup 内存配额的较小值，预留 384 MiB 后按每进程 192 MiB 估算，至少保留一个执行槽位。实际内存用量随查询而变。单进程模式在调用线程内执行。

优先读取 cgroup v2 配额，也支持 cgroup v1 的 CPU 和内存控制器。明确未限制配额时，按 CPU 亲和性和物理内存计算。无法获取物理内存时仍使用已知的容器内存上限。无法识别 CPU 或内存配额，或无法确定内存预算时，记录警告并将进程数限制在 8 以内，同时遵守已知的更低上限。

进程数上限会被缓存，调整运行中容器的配额不会自动重建进程池。要应用新配额，需重启查询服务。

每个查询服务实例共享一个进程池。同一个分块查询一次只排队申请一个空闲槽位，按申请顺序分配。已运行的分块完成时释放槽位，结果按提交顺序合并。HTTP 服务同时执行的请求数仍为 12。

[启动独立中心](../../../docs/zh/install_guide/msmonitor_center.md)时，带 Grafana 的镜像自动启动查询服务。若只需查询，可在 `docker run` 的镜像名之前添加 `-e MSMONITOR_VISUALIZATION=0 -e MSMONITOR_QUERY=1`，并省略 Grafana 端口映射。`center` 构建目标也包含此能力，默认关闭。

多租户模式用 `MSMONITOR_QUERY_TENANT` 指定一个已有租户 ID。兼容原有的 `MSMONITOR_GRAFANA_TENANT`，同时设置时两者必须相同。租户由中心启动配置决定，查询参数不能切换租户。

```bash
docker exec msmonitor-center python /app/center.py query-healthcheck
```

## Python 示例

在中心容器内以文件方式运行，确保 `/app` 在 Python 模块搜索路径中。将作业名和算子名换成实际值。大作业会按需启动子进程，脚本入口应使用 `__main__` 保护。

```python
from time import time

from query import QueryService


def analyze(service, job):
    end = int(time() * 1000)
    start = end - 15 * 60 * 1000
    window = job, start, end
    print(service.jobs(start, end))
    print(service.overview(*window))
    table = service.coverage_ranks(*window, sort="uncovered_communication", page_size=10)
    print(table["rows"])
    if table["step"] is not None:
        print(service.operator_rank_options(*window, step=table["step"]))
    print(service.operator_trends(*window, ["MatMulV2"], kind="Kernel"))


if __name__ == "__main__":
    with QueryService() as queries:
        analyze(queries, "train")
```

## HTTP 与 Python 参数

HTTP 使用 GET。将下表中的 Python 方法名的下划线替换为短横线并加上 `/summary/` 前缀。例如 `coverage_ranks("train", start, end, step=59)` 对应 `/summary/coverage-ranks?job=train&from=<start>&to=<end>&step=59`。时间范围为包含两端的 Unix 毫秒。列表和字典参数先编码为 JSON，再对查询参数进行 URL 编码。HTTP 返回的 JSON 与 Python 返回值结构相同。

| 目标 | Python 方法 | 主要参数 |
| --- | --- | --- |
| 发现作业 | `jobs` | 只传 `start, end`。结果来自标签索引，可能包含同一天其他时间段的作业 |
| 最近上报和节点 | `recent`、`nodes` | 只传 `job` |
| L1 | `overview`、`rank_trend` | `job, start, end`，单卡另传 `rank`。Python 的 `all_steps` 对应 HTTP 的 `all` |
| 成员与筛选 | `groups`、`rank_search`、`group_search` | 搜索支持 `q, limit`。分组搜索另传 `step, mode`，HTTP 用 `list` 表示 `mode` |
| L2 | `ranges`、`coverage_duration`、`coverage_ranks` | 可指定 `ranks=[0,2]`、`selections`。Rank 表省略 `step` 时使用最近上报的 Step |
| L3 算子趋势 | `operator_trend_options`、`operator_trends` | 趋势传 `kind` 和算子名列表 `operators` |
| L3 单步对比 | `operator_rank_options`、`operator_ranks` | 传 `step`，可用 `ranks=[0,2]` 或区间 `ranks="0,2-15"`。对比传 `operators={"Kernel":["MatMulV2"]}` |
| L3 耗时分布 | `kde_options`、`kde` | 传 `step, rank, kind`，分布查询另传 `operator` |

- L2、L3 和成员查询均需 `job, start, end`。通信域筛选可传 `selections=[{"framework":"dp"}]` 或 `[{"group":"分组 ID"}]`。不指定时查全作业。
- Python 的 `ranks=[0,2]` 对应 HTTP 查询参数 `ranks=%5B0%2C2%5D`。省略 `ranks` 或传空数组表示不限制 Rank。兼容看板使用的逗号分隔格式，如 `ranks=0,2`。
- 时间戳、Step、Rank、页码、每页条数和搜索数量接受非负整数或相应的十进制整数字符串。浮点数和布尔值会触发参数错误。
- 两种 Rank 表均支持 `sort, order, page, page_size`，页码从 1 开始。L2 每页默认 64 条、最多 200 条，L3 默认 32 条、最多 64 条。
- `ranges` 和 `coverage_duration` 默认一次返回全部结果。启用 `progressive=true` 后，若 `partial` 为真，需使用相同参数继续请求，直到获得完整快照。不要拼接多次返回的行。
- Python 参数校验失败会抛出 `ValueError`，HTTP 返回 400。访问指标存储失败时抛出 `query.prometheus.PrometheusError`，HTTP 返回 502。
