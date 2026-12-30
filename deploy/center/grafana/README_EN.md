# MSMonitor Grafana Dashboard (beta)

Grafana is deployed with the monitoring center. For the first use, start the container according to the [Center Installation Guide](../../../docs/zh/install_guide/msmonitor_center.md). For multi-tenant deployment, use `MSMONITOR_GRAFANA_TENANT` at startup to specify the tenant ID that the dashboard views.

The aggregated queries of the three dashboards are provided by the [center common query service](../query/README_EN.md). Analysis programs can directly call the Python interface. They can also reuse the aggregation cache and worker processes of the dashboard through the HTTP interface in the center container.

## Login and Viewing Training Jobs

1. Open [L1 Step Duration](http://localhost:3000/d/msmonitor-l1) on the center server. When you access from a personal computer, run the following command on the computer first and keep the terminal open. If the center maps another host port, replace the rightmost `3000` in the command.

   ```bash
   ssh -N -L 3000:127.0.0.1:3000 <user>@<center_server_ip>
   ```

2. Log in with the account `admin`. The initial password of an exclusive deployment is `admin`. For an authenticated deployment, run `cat "$HOME/msmonitor-center/config/grafana-admin-password"` on the center server to view the initial password. When you reuse a data volume, use the original password.
3. Select the training job name and the time range that covers the training. All nodes of a multi-node training use the same `--job-id`. Training jobs that need to be viewed separately use different names. For the operations of the three dashboards, refer to the [Cluster Job-Level Monitoring Guide](../../../docs/zh/user_guide/msmonitor_instruct.md#2-监控内容说明).

## Troubleshooting

- **The page cannot be opened.** Check the host port and SSH forwarding. Run the following command on the center server to check Grafana and the dashboard query service. If you use a custom container name, replace `msmonitor-center`.

  ```bash
  docker exec msmonitor-center python /app/center.py visualization-healthcheck
  ```

- **You can log in but there is no training data.** First select the time range that covers the training, and then select the job name. If the job is not in the list, check the `--job-id` of the training node. Confirm that `--monitor-target` contains `metric` and `--remote-write-url` points to the center and tenant where the dashboard is located.

<details>
<summary>Accessing custom reported status metrics (optional)</summary>

When you start the center, you can use `MSMONITOR_EXPECTED_RANKS_METRIC` to specify the expected Rank count metric. Use `MSMONITOR_RECEIVED_TIMESTAMP_METRIC` to specify the received time metric (Unix seconds). Use `MSMONITOR_RUN_STATUS_METRIC` to specify the job status metric (0: ended, 1: running, 2: failed). These metrics are associated with jobs through `job_name`. `MSMONITOR_REPORT_WAIT_SECONDS` sets the number of seconds to wait for the remaining Ranks to report.

</details>
