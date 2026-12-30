# Grafana Query Performance Test

Run commands in this directory. `run.sh` supports demonstration, independent interface timing, Chromium first-screen testing, and comparison between the old and new backends. Each run creates an isolated Center container and automatically generates and imports data. No training job or existing data volume is required. The default backend is `deploy/center/query` in the workspace. After you modify the query code, you can reuse the existing image.

## One-Click Running

Linux, Bash, Python 3, curl, Docker, and a Center image with the corresponding Grafana dashboard are required. The container binds only the loopback address and uses the default admin account and password of the test image. The demonstration and interface-only tests do not require Node.js.

```bash
export CENTER_IMAGE=msmonitor-center:master-c22938a69d73

# Historical data of 16 cards and continuous heartbeats. Open the three printed links. Press Ctrl+C to stop and clean up
bash run.sh --mode demo --level all --ranks 16 --steps 100

# Test only the independent interfaces. Each group runs 3 rounds by default
bash run.sh --level l2 --ranks 10240 --steps 100 --pages 0
bash run.sh --level l3 --ranks 10240 --steps 100 --pages 0

# Additional dependencies for the browser test. Skip the installation if Playwright has been configured
D=$(mktemp -d)
export NODE_PATH="$D/node_modules" PLAYWRIGHT_BROWSERS_PATH="$D/browsers"
npm install --prefix "$D" --ignore-scripts playwright-core@1.55.0
node "$NODE_PATH/playwright-core/cli.js" install chromium --only-shell

# Test the three dashboards of the same job in sequence: 1 round of independent interfaces for each level and 1 first-screen round for each dashboard
bash run.sh --mode performance --level all --ranks '16 10240' --steps 100 --runs 1 --pages 1
```

| `--level` | Generated Data | Interfaces Independently Timed Through the Grafana Proxy |
|---|---|---|
| `l1` (default) | Step, iteration duration, validity, and time boundaries | `overview` |
| `l2` | Step, communication domain, Host and Device Range, and coverage of the five activities | `groups`, `ranges`, `coverage-duration`, `coverage-ranks` |
| `l3` | Step, communication domain, routing statistics of the two operator types, and KDE clustering | `groups`, `operator-trend-options`, `operator-rank-options`, `operator-ranks`, `operator-trends` of the two types respectively, `kde-options`, `kde` |
| `all` | The three levels share one set of Step and communication domain data | The preceding 14 groups. Common interfaces are tested only once |

Each Rank belongs to a TP group within a node and a DP group across nodes. L2 generates dataloader, forward, and backward. L3 generates MatMulV2, FlashAttentionScore, hcom_allReduce_, and hcom_reduceScatter_. There are 6 combinations of operators and streams in total, and each combination has two clusters. The Rank table uses the last step, the trend covers all steps, and KDE uses Rank 0 of the last step. The synthetic data is easy to reproduce. It is different from the historical job replay in the following that retains 59 operator types. The durations of the two cannot be directly compared.

The default port is 28300. You can change it through `--port`. The CPU quota is the smaller value of the available cores of the local machine and 12. The memory limit is 32 GiB. You can override them through `BENCH_CPUS` and `BENCH_MEMORY`. The performance mode generates jobs of 128, 1024, 2048, 2049, 4096, 8192, and 10240 cards in sequence by default. Each level has one job, and the jobs share the empty container of this round. It is recommended that you first run `--ranks 16`. The `all` job of 10,240 cards and 100 steps contains 1,392,640 time series and 137,236,480 samples. The import and readback take several minutes.

### How to Read the Results

Before timing, the script imports and reads back all time series with a maximum of 256 Ranks per batch. It uses a maximum of 4 parallel processes and checks the sample count of each label combination. Before browser navigation, three rounds of heartbeats are additionally supplemented separately. Writing is stopped during timing. Each level defaults to 3 rounds of independent interfaces and 1 round of first-screen for each selected dashboard. `--pages 0` skips the browser. The first-screen timing starts from navigation and ends when the required panels finish rendering. The interfaces in the page run concurrently.

- L1 checks the Step trend, single Rank trend, latest report, and number of online nodes.
- L2 waits for two charts, the Rank table, and the progressive query to complete. The progressive query is timed from the first request to the final complete response. It checks the Range name, coverage fields, and actual reported Rank count of each step.
- L3 records the query duration of the Step selector and the default Rank. It waits for two operator trend charts, the Rank chart, and the two types of KDE components. It checks the computing and communication operators, actual reported Rank count, streams, cluster count, and call count. Both L2 and L3 wait for the communication domain response to be completely returned before the first-screen timing ends. They also verify the communication domain members and the durations of the first page of the Rank table.

The output directory is `runs/<version>-<random number>/`. View the valid rounds and the median duration of each item in `report.md`. When a request fails, is missing, or the data is incomplete, the script returns a non-zero value. Failed samples are not counted in the median. `api.jsonl` and `pages.jsonl` retain the request and page details. `jobs.jsonl`, `readback.jsonl`, and `environment.txt` respectively record the data generation list, readback count, and image and backend checksums. The script stops and deletes the container of this round at exit.

## Comparison Between the Old and New Backends

```bash
end=$(($(date +%s%3N) - 120000))
args=(--level all --ranks 1024 --steps 100 --end "$end")
bash run.sh --backend image "${args[@]}"
bash run.sh --backend current "${args[@]}"
# Replace the two directories with the actual paths output by the preceding commands
python3 compare.py runs/image-XXXXXXXX runs/current-XXXXXXXX
```

`image` uses the backend built in the image. `current` mounts the workspace backend in read-only mode. The two runs use the same image, level, seed, and absolute time. The query end point moves 1 millisecond per round to avoid completely the same result cache. Historical shards can still be reused. The historical window is at least two minutes before the current time to avoid triggering near-real-time incremental reuse. Keep the time within the database retention period and the recent 7 days of the recent query. The comparison script requires that the data generation list, valid rounds, and first-round results of all independent interfaces are consistent. Minor errors are allowed for floating-point numbers.

## Offline Generation

Only the Python 3 standard library is required. The default is 16 cards, 8 cards per node, 100 steps, and 3 rounds of heartbeats. Each step starts from a common starting point. Each Rank completes 0 to 5% early and waits for the next step. The end time precision is millisecond. The same parameters and a fixed end time can reproduce the data. Each metric of each Rank is generated with one row per maximum 500 steps.

```bash
python3 generate.py --level all --ranks 10240 --steps 100 --beats 0 --dry-run
python3 generate.py --level l3 --job example --end 1797337440000 --output /tmp/l3.jsonl
python3 generate.py --help
python3 -m unittest test_synthetic test_query_bench test_levels
```

By default, VictoriaMetrics JSON Lines data is written to standard output, and the list is written to standard error. Only when `--import-local` is explicitly passed, data is imported to the local vminsert tenant 10 of the environment. This is limited to use in the isolated test container.

## L1 Performance Target

Confirmed on 2026-12-14. The target applies to the L1 Step Duration dashboard. The regular request duration of each interface is counted from the time the browser sends the request to the time the complete response is received. P95 is counted for each interface respectively, and the target is **≤ 10 seconds**.

| Interface | Function | Regular Duration Target |
|---|---|---:|
| `overview` | Step duration | ≤ 5 seconds |
| `rank-trend` | Single Rank trend | ≤ 5 seconds |
| `recent` | Latest Step report | ≤ 1 second |
| `nodes` | Node heartbeat | ≤ 1 second |

| Page Operation | Timing Range | Duration Target |
|---|---|---:|
| First loading | From opening the L1 dashboard of the selected job to the completion of valid data rendering of the four panels | ≤ 10 seconds |
| Automatic refresh | From the global refresh trigger to the completion of data update of the related panels of this round | ≤ 10 seconds |

Record the results by card count, query window, and write scenario respectively. A panel that times out, reports an error, or retains only old data is recorded as a failure. The default three rounds of tests are used only for quick regression. The samples are insufficient to accept P95.

## Using an Existing Job to Compare L2 and L3 Queries

`query_bench.py` reads only the existing static job in the isolated test center. The job must contain continuous Step, Range, coverage, and the two types of operator data. The selected operators should be reported by all Ranks in every step. If you need to generate data yourself, select `--level all` in the demo mode and use the time window, job name, and step count in the list.

Run the following commands in this directory. Replace the container name, job name, time range of the closed interval (Unix milliseconds), card count, step count, last Step, and operator names. Use the values corresponding to the test data.

```bash
container=msmonitor-bench
docker cp query_bench.py "$container:/tmp/query_bench.py"
docker exec -e PYTHONPATH=/app "$container" python /tmp/query_bench.py \
  --job full --start 1797679765985 --end 1797680491213 \
  --ranks 10240 --steps 59 --last 59 \
  --kernel MatMulV2 --communication hcom_allReduce_ --native
```

Each line records a group of queries. The two numbers in the array are the durations of the first call and the immediate repeated call of this test, in seconds. Before the first call, the database or service may have a cache. The script checks Step, the Rank count of each step, and the total number of single-step tables. It also checks the length of the first page and the existence of operators. For each row of the first page of the Rank table, L2 checks the five durations of computing, communication, overlap, unmasked communication, and idleness. L3 checks the durations of the specified computing and communication operators. Each item must be a finite non-negative number. Zero is allowed.

When `--native` is enabled, the Python and HTTP return values are also compared. The relative tolerance of floating-point numbers is `1e-10`, and the absolute tolerance is `1e-9`. The old center does not support the Python interface. Remove `--native` to test only HTTP.

### 10,240 Rank Actual Measurement Record

On an ARM64 center container limited to 12 cores and 32 GiB of memory, the VictoriaMetrics data directory uses tmpfs. The 8-Rank job was expanded to 10,240 Ranks in groups of 8 cards. 59 Steps, 52 computing operator types, and 7 communication operator types were retained. A total of 609,642,240 samples were imported. After writing was stopped, the following pages were opened in sequence. The same database, the same Grafana image, and a single local Chromium client (1920 × 2160) were used. The query process was restarted each time the query version was switched. The database cache was retained.

| From Navigation to Page Ready | Original b72089b, after warm-up | Common query version, after warm-up |
| --- | ---: | ---: |
| L2 latest 10 steps | 5.40 s | 4.48 s |
| L2 all 59 steps | 8.74 s | 6.94 s |
| L3 step 59, single-step window | Operator options returned 502 after about 30 s | 5.42 s |
| L3 step 59, 59-step window | Two operator trends returned 502 after about 30 s | 7.42 s |

The first two L2 navigations of the original version after data import were 7.79 s and 10.03 s. The single-step L3 also timed out. The first round of the common query version was 4.81 s, 7.10 s, 6.68 s, and 8.08 s respectively. L2 waits for two charts, the Rank table, and the progressive request to complete. L3 waits for two trend charts, the Rank chart, and the two types of distribution components. After warm-up, the sampled peak of the total RSS of the Python processes of the common query version was about 899 MiB. The sampling interval was 0.5 seconds. Shared memory pages of repeated computing are included. These are single observations of static replay. They cannot represent the P95 under continuous writing of a real 10,000-card cluster or multi-user concurrency.

Another test restarted the query process and let a local HTTP client execute the preceding seven groups of queries in sequence. The L2 and L3 pages of 59 steps were opened at the same time. The time windows of the two ends differed by 1 millisecond. Historical shards could still be reused. The two pages took 7.68 s and 9.26 s respectively. The totals of the two Rank tables were both 10,240.

When `query_bench.py --native` runs alone, the HTTP and Python instances each hold a cache. The following table lists the first call duration of the 59-step window, in seconds. Each group tests HTTP first and then Python. The database cache may favor the latter call. These numbers are used to compare the two access methods. They cannot directly infer the overhead of the Python function itself.

| Query | Local HTTP | Python |
| --- | ---: | ---: |
| Range | 2.09 | 2.10 |
| Coverage duration | 3.35 | 3.39 |
| Coverage Rank table | 0.56 | 0.61 |
| Step 59 operator options | 0.16 | 0.14 |
| Operator Rank table | 0.97 | 0.93 |
| MatMulV2 trend | 1.14 | 1.20 |
| hcom_allReduce_ trend | 3.29 | 3.21 |

On the preceding job, you can use the following list format before running the browser. Continue to use the Playwright environment variables in the preceding text. Set the Grafana port according to the actual situation. `PAGE_RUN` controls the millisecond offset of the historical window. The average step length of this sample is 12,292 milliseconds.

```bash
mkdir -p runs
printf '%s\n' '{"job":"full","last":59,"end":1797680486113}' > runs/l23-jobs.jsonl
GRAFANA_PORT=28300 PAGE_RUN=100 node browser.cjs runs/l23-jobs.jsonl \
  full/10/l2,full/59/l2,full/1/l3,full/59/l3
```
