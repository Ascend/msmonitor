# Center Common Query

Both Grafana and analysis programs can use `QueryService`. The service accesses VictoriaMetrics through the read-only proxy of the center. It aligns Step, Rank, and operators by sample time. The training side continues to report metrics through Remote Write. The original series read during the query participate in computing only in the memory. No new time series database or result file is generated.

## Selecting the Calling Method

- An independent Agent that shares the center service with the dashboard is advised to access `http://127.0.0.1:19103/summary/`. The same service instance can merge the same concurrent queries and share the aggregation result cache and process pool.
- You can also directly use `QueryService` in a Python process to reuse all computing logic. No access to 19103 is required during the calling. Each instance has its own cache and process pool. It is recommended that each tenant reuse one instance for a long time. Treat the return value as read-only. Copy it before you rewrite it.

The preceding addresses are all loopback addresses in the network namespace of the center container. 19103 is used only by trusted local clients. 19104 is the metric read proxy bound to a specified tenant. Do not map them to the external network. The browser continues to use the Grafana login and data source proxy. The external port 8443 of the center does not provide `/summary/`.

## Startup and Check

When you [start an independent center](../../../docs/zh/install_guide/msmonitor_center.md), the image with Grafana automatically starts the query service. If you only need the query function, add `-e MSMONITOR_VISUALIZATION=0 -e MSMONITOR_QUERY=1` before the image name in `docker run` and omit the Grafana port mapping. The `center` build target also includes this capability, which is disabled by default.

In multi-tenant mode, use `MSMONITOR_QUERY_TENANT` to specify an existing tenant ID. The original `MSMONITOR_GRAFANA_TENANT` is compatible. When both are set, they must be the same. The tenant is determined by the startup configuration of the center. Query parameters cannot switch the tenant.

```bash
docker exec msmonitor-center python /app/center.py query-healthcheck
```

## Python Example

Run the following as a file in the center container. Ensure that `/app` is in the Python module search path. Replace the job name and operator name with actual values. A large job starts subprocesses as needed. The script entry should use the `__main__` protection.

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

## HTTP and Python Parameters

HTTP uses GET. Replace the underscores in the Python method names in the following table with hyphens and add the `/summary/` prefix. For example, `coverage_ranks("train", start, end, step=59)` corresponds to `/summary/coverage-ranks?job=train&from=<start>&to=<end>&step=59`. The time range is Unix milliseconds including both ends. List and dictionary parameters are first encoded as JSON and then URL-encoded as query parameters. The JSON returned by HTTP has the same structure as the Python return value.

| Target | Python Method | Main Parameters |
| --- | --- | --- |
| Discovering jobs | `jobs` | Only `start, end` are passed. The result comes from the label index and may include jobs of other time ranges on the same day |
| Latest report and nodes | `recent`, `nodes` | Only `job` is passed |
| L1 | `overview`, `rank_trend` | `job, start, end`. A single card additionally passes `rank`. Python `all_steps` corresponds to HTTP `all` |
| Members and filtering | `groups`, `rank_search`, `group_search` | Search supports `q, limit`. Group search additionally passes `step, mode`. HTTP uses `list` to represent `mode` |
| L2 | `ranges`, `coverage_duration`, `coverage_ranks` | You can specify `ranks=[0,2]` and `selections`. When the Rank table omits `step`, the latest reported Step is used |
| L3 operator trend | `operator_trend_options`, `operator_trends` | The trend passes `kind` and the operator name list `operators` |
| L3 single-step comparison | `operator_rank_options`, `operator_ranks` | Pass `step`. You can use `ranks=[0,2]` or the interval `ranks="0,2-15"`. The comparison passes `operators={"Kernel":["MatMulV2"]}` |
| L3 duration distribution | `kde_options`, `kde` | Pass `step, rank, kind`. The distribution query additionally passes `operator` |

- L2, L3, and member queries all require `job, start, end`. Communication domain filtering can pass `selections=[{"framework":"dp"}]` or `[{"group":"group ID"}]`. When no value is specified, the entire job is queried.
- Python `ranks=[0,2]` corresponds to the HTTP query parameter `ranks=%5B0%2C2%5D`. Omitting `ranks` or passing an empty array indicates that Rank is not limited. The comma-separated format used by the dashboard is compatible, such as `ranks=0,2`.
- Timestamps, Step, Rank, page numbers, entries per page, and search counts accept non-negative integers or corresponding decimal integer strings. Floating-point numbers and Boolean values trigger parameter errors.
- Both Rank tables support `sort, order, page, page_size`. The page number starts from 1. L2 defaults to 64 entries per page and allows a maximum of 200 entries. L3 defaults to 32 entries and allows a maximum of 64 entries.
- `ranges` and `coverage_duration` return all results at once by default. After `progressive=true` is enabled, if `partial` is true, continue to request with the same parameters until a complete snapshot is obtained. Do not concatenate the rows returned multiple times.
- A Python parameter verification failure throws `ValueError`, and HTTP returns 400. A failure to access the metric store throws `query.prometheus.PrometheusError`, and HTTP returns 502.
