# Copyright (c) 2026 Huawei Technologies Co.,Ltd.
# MindStudio is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Step-based aggregations shared by the three dashboards."""

from collections import OrderedDict, defaultdict
from functools import lru_cache
from math import floor, isfinite
from re import escape
from threading import Lock
from time import monotonic, time

from l2 import DURATION, STEP, L2Queries, ResultCache, numeric_ranks, rank_match, worker_count
from l2_ranks import CoverageRanks
from operator_ranks import OperatorRanks
from operator_trends import OP_STEP, DomainOperatorTrends, newer, rank_id, step_id
from prometheus import DAY, HOUR, PREFIX, Prometheus, selector

STEP_END = PREFIX + "step_end_timestamp_seconds"
NODE_HEARTBEAT = PREFIX + "process_heartbeat"
RANK_HEARTBEAT = PREFIX + "rank_heartbeat"
HEARTBEAT_TIMEOUT_SECONDS = 60
REPLAY_MS = 60_000
FULL_SCAN_INTERVAL_SECONDS = 120
VALID = PREFIX + "step_summary_valid"
GROUP = PREFIX + "comm_group_member"
OP_CALLS = PREFIX + "operator_calls"
CLUSTER = PREFIX + "operator_cluster_"
CLUSTER_FIELDS = {
    "calls": "calls",
    "min_seconds": "min",
    "max_seconds": "max",
    "p50_seconds": "p50",
    "p99_seconds": "p99",
}


def step_keys(rows):
    return {
        (labels.get("rank"), stamp): step
        for metric, labels, stamp, value in rows
        if metric == STEP and (step := step_id(value)) is not None
    }


def durations(rows, keys):
    invalid = {(labels.get("rank"), stamp) for metric, labels, stamp, value in rows if metric == VALID and value <= 0}
    for metric, labels, stamp, value in rows:
        if metric != DURATION or value < 0 or (rank := rank_id(labels)) is None:
            continue
        key = labels["rank"], stamp
        if key in keys and key not in invalid:
            yield keys[key], rank, stamp, value * 1000


def fresh_bucket():
    return {"count": 0, "_sum": 0.0, "fast": None, "slow": None}


def add_rank(bucket, rank, duration):
    bucket["count"] += 1
    bucket["_sum"] += duration
    fast, slow = bucket["fast"], bucket["slow"]
    if fast is None or (duration, rank) < (fast["ms"], fast["rank"]):
        bucket["fast"] = {"rank": rank, "ms": duration}
    if slow is None or (-duration, rank) < (-slow["ms"], slow["rank"]):
        bucket["slow"] = {"rank": rank, "ms": duration}


def summarize_reporting(bucket, expected, received, wait_seconds, now):
    count = bucket["count"]
    missing = None
    status = "应报数未知"
    if expected is not None:
        if count >= expected:
            missing, status = 0, "已收齐" if count == expected else "实报超过应报"
        elif received is None or wait_seconds is None:
            status = "上报状态未知"
        elif now < received + wait_seconds:
            status = "上报中"
        else:
            missing, status = expected - count, "缺报"
    return {
        "step": bucket["step"],
        "count": count,
        "expected": expected,
        "missing": missing,
        "status": status,
        "mean": bucket["_sum"] / count if count else None,
        "spread": bucket["slow"]["ms"] - bucket["fast"]["ms"] if count >= 2 else None,
        "fast": bucket["fast"],
        "slow": bucket["slow"],
    }


def add_sample(bucket, rank, stamp, duration):
    if "_last_sample" not in bucket:
        bucket["_first_sample"] = bucket["_last_sample"] = stamp
    else:
        if stamp < bucket["_first_sample"]:
            bucket["_first_sample"] = stamp
        if stamp > bucket["_last_sample"]:
            bucket["_last_sample"] = stamp
    if duration is not None:
        add_rank(bucket, rank, duration)


def aligned_samples(series):
    """Return unique step snapshots only if the raw streams agree exactly."""
    columns = {labels["__name__"]: values for labels, values in series}
    if len(columns) != len(series) or STEP not in columns or DURATION not in columns:
        return None
    steps, lengths, flags = columns[STEP], columns[DURATION], columns.get(VALID)
    if len(steps) != len(lengths) or (flags is not None and len(flags) != len(steps)):
        return None
    result = {}
    previous = -1
    for i, (timestamp, raw_step) in enumerate(steps):
        stamp = round(timestamp * 1000)
        if stamp <= previous or lengths[i][0] != timestamp or (flags is not None and flags[i][0] != timestamp):
            return None
        previous = stamp
        step = step_id(float(raw_step))
        if step is None or step in result:
            return None
        value = float(lengths[i][1])
        valid = float(flags[i][1]) if flags is not None else 1
        invalid = isfinite(valid) and valid <= 0
        duration = value * 1000 if isfinite(value) and value >= 0 and not invalid else None
        result[step] = (stamp, duration)
    return result


def collect_retries(series, rank, pending, received_metric, received):
    # Preserve timestamp joins, retries and invalidations across hour boundaries.
    rows = [
        (metric["__name__"], metric, round(ts * 1000), number)
        for metric, values in series
        for ts, raw in values
        if isfinite(number := float(raw))
    ]
    keys = step_keys(rows)
    for (_, stamp), step in keys.items():
        newer(pending[step], rank, stamp, None)
    for step, _, stamp, duration in durations(rows, keys):
        newer(pending[step], rank, stamp, duration)
    if received_metric:
        for metric, tags, stamp, value in rows:
            key = tags["rank"], stamp
            if metric == received_metric and key in keys and value > 0:
                step = keys[key]
                received[step] = min(value, received.get(step, value))


def rank_partition(prom, labels, start, end, received_metric):
    """Reduce one disjoint rank batch. Never send raw matrices between processes."""
    metrics = [STEP, DURATION, VALID]
    if received_metric:
        metrics.append(received_metric)
    buckets, received = defaultdict(fresh_bucket), {}
    pending = defaultdict(dict)
    for since in range(start, end + 1, HOUR):
        by_rank = defaultdict(list)
        for row in prom.matrix(metrics, labels, since, min(since + HOUR - 1, end)):
            rank = rank_id(row["metric"])
            if rank is not None:
                by_rank[rank].append((row["metric"], row["values"]))
        for rank, series in by_rank.items():
            if not received_metric and end - start < HOUR:
                snapshots = aligned_samples(series)
                if snapshots is not None:
                    for step, (stamp, duration) in snapshots.items():
                        add_sample(buckets[step], rank, stamp, duration)
                    continue
            collect_retries(series, rank, pending, received_metric, received)
    for step, ranks in pending.items():
        for rank, (stamp, duration) in ranks.items():
            add_sample(buckets[step], rank, stamp, duration)
    return dict(buckets), received


def remote_rank_partition(url, args):
    prom = Prometheus()
    prom.url = url
    return rank_partition(prom, *args)


def merge_ranks(buckets, part):
    for step, source in part.items():
        if step not in buckets:
            buckets[step] = source
            continue
        target = buckets[step]
        target["count"] += source["count"]
        target["_sum"] += source["_sum"]
        target["_first_sample"] = min(target["_first_sample"], source["_first_sample"])
        target["_last_sample"] = max(target["_last_sample"], source["_last_sample"])
        for key, sign in (("fast", 1), ("slow", -1)):
            candidate, current = source[key], target[key]
            if candidate and (
                not current or (sign * candidate["ms"], candidate["rank"]) < (sign * current["ms"], current["rank"])
            ):
                target[key] = candidate


def reusable_prefix(old, start, since):
    """Retain only complete steps. Move the replay boundary back across overlapping steps."""
    prefix = {}
    for step, bucket in sorted(old.items(), key=lambda item: item[1]["_last_sample"], reverse=True):
        first, last = bucket["_first_sample"], bucket["_last_sample"]
        if last < start:
            break
        if last >= since:
            since = min(since, first)
        elif first < start:
            # The left edge splits a step. Rebuild rather than count expired ranks.
            return {}, start
        else:
            prefix[step] = bucket
    return prefix, since


class Summary:
    def __init__(self, prom, expected_metric="", received_metric="", state_metric="", wait_seconds=None):
        self.prom = prom
        self.l2_queries = L2Queries(prom)
        self.coverage_ranks = CoverageRanks(prom)
        self.domain_trends = DomainOperatorTrends(prom)
        self.operator_ranks = OperatorRanks(prom, self.coverage_ranks)
        self.rank_lookup = ResultCache(128)
        self.expected_metric = expected_metric
        self.received_metric = received_metric
        self.state_metric = state_metric
        self.wait_seconds = wait_seconds
        self.overviews = ResultCache(24)
        self.rolling = OrderedDict()
        self.rolling_lock = Lock()

    def partitions(self, scope, start, end):
        ranks = self.prom.labels(STEP, "rank", scope, start, end)
        concrete = sorted(numeric_ranks(ranks))
        if len(concrete) <= 2048:
            yield {**scope, "rank!=": "all"}
            return
        for index in range(0, len(concrete), 2048):
            batch = concrete[index : index + 2048]
            yield {**scope, **rank_match(batch)}

    def _rank_buckets(self, scope, start, end):
        batches = [(labels, start, end, self.received_metric) for labels in self.partitions(scope, start, end)]
        # Long ranges retain retry state across windows. Do not multiply that memory by the worker count.
        if end - start < HOUR and isinstance(self.prom, Prometheus) and len(batches) > 1 and worker_count() > 1:
            parts = self.l2_queries.parallel_partitions(iter(batches), remote_rank_partition)
        else:
            parts = (rank_partition(self.prom, *args) for args in batches)
        buckets, received = {}, {}
        for part, stamps in parts:
            merge_ranks(buckets, part)
            for step, stamp in stamps.items():
                received[step] = min(stamp, received.get(step, stamp))
        return buckets, received

    def _rolling_ranks(self, scope_key, start, end):
        scope = dict(scope_key)
        # Only reuse recent, moving queries. Custom receipt times and arbitrary
        # historical windows always use the complete time range.
        if self.received_metric or not REPLAY_MS < end - start < HOUR or abs(time() * 1000 - end) > 60_000:
            return self._rank_buckets(scope, start, end)
        key = scope_key, end - start
        with self.rolling_lock:
            previous = self.rolling.get(key)
        now = monotonic()
        buckets = None
        if previous:
            old_end, expires, old = previous
            if now < expires and old_end < end and start < old_end - REPLAY_MS:
                # Replay from the previous window's tail to pick up late samples.
                # reusable_prefix may move the boundary earlier to avoid splitting a Step.
                prefix, since = reusable_prefix(old, start, old_end - REPLAY_MS)
                if prefix and since > start:
                    tail, _ = self._rank_buckets(scope, since, end)
                    if not any(step in prefix for step in tail):
                        buckets = {**prefix, **tail}
        if buckets is None:
            buckets, _ = self._rank_buckets(scope, start, end)
            # Corrections before the replay boundary may be missed until the next full scan.
            # Keep this deadline across incremental queries so frequent refreshes cannot
            # postpone that scan indefinitely. Expiry triggers a rescan on the next query.
            expires = now + FULL_SCAN_INTERVAL_SECONDS
        with self.rolling_lock:
            current = self.rolling.get(key)
            if current is None or current[0] <= end or current[1] <= now:
                self.rolling[key] = end, expires, buckets
                self.rolling.move_to_end(key)
                if len(self.rolling) > 24:
                    self.rolling.popitem(last=False)
        return buckets, {}

    def _overview(self, scope_key, start, end):
        scope = dict(scope_key)
        ranks, received = self._rolling_ranks(scope_key, start, end)
        # Add job-level metadata to a private copy, never to cached rank aggregates.
        buckets = {step: dict(bucket) for step, bucket in ranks.items()}
        expected = {}
        extras = [metric for metric in (self.expected_metric, self.received_metric) if metric]
        matchers = {**scope, "rank=~": "all|"}
        for rows in self.prom.windows([STEP, *extras], matchers, start, end, width=12 * HOUR):
            keys = {stamp: step for (_, stamp), step in step_keys(rows).items()}
            for step in set(keys.values()) - buckets.keys():
                buckets[step] = fresh_bucket()
            for metric, labels, stamp, value in rows:
                if metric == STEP:
                    continue
                labelled_step = labels.get("step", "")
                step = int(labelled_step) if labelled_step.isdecimal() else keys.get(stamp)
                if step is None:
                    continue
                if step not in buckets:
                    buckets[step] = fresh_bucket()
                if metric == self.expected_metric and value >= 0 and value.is_integer():
                    newer(expected, step, stamp, int(value))
                elif metric == self.received_metric and value > 0:
                    received[step] = min(value, received.get(step, value))

        for step, bucket in buckets.items():
            bucket.update(step=step, _expected=expected.get(step, (0, None))[1], _received=received.get(step))
        return buckets

    def overview(self, scope, start, end):
        key = tuple(sorted(scope.items())), start, end
        return self.overviews.get(key, 10, lambda: self._overview(*key))

    def overview_result(self, scope, start, end):
        buckets = self.overview(scope, start, end)
        now = time()
        rows = [
            summarize_reporting(
                buckets[step], buckets[step]["_expected"], buckets[step]["_received"], self.wait_seconds, now
            )
            for step in sorted(buckets)
        ]
        reports = ((bucket["_last_sample"], step) for step, bucket in buckets.items() if "_last_sample" in bucket)
        latest = max(reports, default=None)
        return {"rows": rows, "latest_step": latest[1] if latest else None}

    def recent(self, scope):
        now = round(time() * 1000)
        data = {"received": None, "source": None, "step": None, "state": None}
        ranks = {**scope, "rank=~": "[0-9]+"}
        # The largest step ID can belong to an older execution of the same job.
        # Select the rank with the newest step timestamp, then read its matching index.
        series = selector([STEP_END], ranks)
        for window in ("5m", "7d"):
            latest = self.prom.vector(f"topk(1, last_over_time({series}[{window}]))", now)
            if latest:
                row = latest[0]
                seconds = float(row["value"][1])
                if 0 < seconds <= now / 1000:
                    data.update(received=seconds, source="step")
                    identity = {**scope, **{k: v for k, v in row["metric"].items() if k != "__name__"}}
                    indices = self.prom.vector(f"last_over_time({selector([STEP], identity)}[{window}])", now)
                    if indices:
                        data["step"] = step_id(float(indices[0]["value"][1]))
                break
        for metric, field in ((self.received_metric, "received"), (self.state_metric, "state")):
            if not metric:
                continue
            expression = f"max(last_over_time({selector([metric], scope)}[7d]))"
            rows = self.prom.vector(expression, now)
            if rows:
                value = float(rows[0]["value"][1])
                if field == "received" and 0 < value <= now / 1000 and value >= (data["received"] or 0):
                    data.update(received=value, source="receiver")
                if field == "state":
                    data[field] = {0: "已结束", 1: "运行中", 2: "失败"}.get(value)
        return data

    def nodes(self, scope):
        now = time()
        result = {"asOf": now, "timeoutSeconds": HEARTBEAT_TIMEOUT_SECONDS, "nodes": []}
        at = int(now * 1000)
        beats = self.prom.vector(f"last_over_time({selector([NODE_HEARTBEAT], scope)}[1d])", at)
        nodes = {}
        for sample in beats:
            ip = sample["metric"].get("node_ip")
            stamp = float(sample["value"][1])
            if ip and stamp > 0:
                nodes[ip] = {
                    "ip": ip,
                    "lastSeen": stamp,
                    "online": now - stamp <= HEARTBEAT_TIMEOUT_SECONDS,
                    "ranks": [],
                }
        if any(node["online"] for node in nodes.values()):
            series = selector([RANK_HEARTBEAT], scope)
            rows = self.prom.vector(f"last_over_time({series}[{HEARTBEAT_TIMEOUT_SECONDS}s])", at)
            for row in rows:
                node = nodes.get(row["metric"].get("node_ip"))
                rank = rank_id(row["metric"])
                if node and node["online"] and rank is not None and float(row["value"][1]) == node["lastSeen"]:
                    node["ranks"].append(rank)
        offline = tuple(sorted((ip, node["lastSeen"]) for ip, node in nodes.items() if not node["online"]))
        if offline:
            for ip, ranks in self._offline_ranks(tuple(sorted(scope.items())), offline).items():
                nodes[ip]["ranks"] = ranks
        for node in nodes.values():
            node["ranks"] = sorted(set(node["ranks"]))
        result["nodes"] = [nodes[ip] for ip in sorted(nodes)]
        return result

    @lru_cache(maxsize=8)
    def _offline_ranks(self, scope_key, offline):
        # Query only the final snapshot of stale nodes. Group timestamps into minutes so an
        # entire cluster disconnecting together still costs a bounded number of TSDB queries.
        batches = defaultdict(dict)
        for ip, stamp in offline:
            batches[int(stamp // 60)][ip] = stamp
        memberships = defaultdict(list)
        for minute, stamps in batches.items():
            labels = {**dict(scope_key), "node_ip=~": "|".join(map(escape, stamps))}
            series = selector([RANK_HEARTBEAT], labels)
            rows = self.prom.vector(f"last_over_time({series}[61s])", (minute + 1) * 60_000)
            for sample in rows:
                ip = sample["metric"].get("node_ip")
                rank = rank_id(sample["metric"])
                if rank is not None and float(sample["value"][1]) == stamps.get(ip):
                    memberships[ip].append(rank)
        return memberships

    def rank_trend(self, scope, start, end, rank, all_steps=False):
        if all_steps:
            end = (int(time()) // 10 * 10 + 10) * 1000
            start = end - 7 * DAY
        buckets = self.overview(scope, start, end)
        rank_values = {}
        for rows in self.prom.windows([STEP, DURATION, VALID], {**scope, "rank": str(rank)}, start, end):
            for step, _, stamp, duration in durations(rows, step_keys(rows)):
                newer(rank_values, step, stamp, duration)
        return [
            {
                "step": step,
                "mean": bucket["_sum"] / bucket["count"] if bucket["count"] else None,
                "duration": rank_values.get(step, (0, None))[1],
            }
            for step, bucket in sorted(buckets.items())
        ]

    @lru_cache(maxsize=24)
    def _topology(self, scope_key, start, end, version):
        snapshots = defaultdict(dict)
        for _, labels, stamp, value in self.prom.rows([GROUP], dict(scope_key), start - 7 * DAY, end + 300_000):
            rank = rank_id(labels)
            group = labels.get("comm_group")
            if rank is None or not group or value <= 0:
                continue
            snapshots[rank].setdefault(stamp, {})[group] = labels.get("group_name", "")
        return snapshots

    def group_list(self, scope, start, end):
        snapshots = self.group_history(scope, start, end)
        groups = {}
        for rank, history in snapshots.items():
            stamp = max((ts for ts in history if ts <= end), default=min(history))
            for group, name in history[stamp].items():
                data = groups.setdefault(group, {"type": name, "ranks": set()})
                if not data["type"]:
                    data["type"] = name
                data["ranks"].add(rank)
        return [
            {"id": group, "type": data["type"], "ranks": sorted(data["ranks"])}
            for group, data in sorted(groups.items())
        ]

    def group_history(self, scope, start, end):
        return self._topology(tuple(sorted(scope.items())), start, end, floor(time() / 30))

    def l2(self, scope, start, end, mode, ranks, selections, progressive=False):
        result = self.l2_queries.query(
            scope, start, end, mode, ranks, selections, lambda: self.group_history(scope, start, end), progressive
        )
        return {**result, "unit": "ms"}

    def search_ranks(self, scope, start, end, prefix, limit):
        if prefix and not (prefix.isascii() and prefix.isdecimal()):
            return {"ranks": [], "more": False}
        key = ("search", tuple(sorted(scope.items())), start, end, prefix, limit)

        def load():
            matcher = prefix + "[0-9]*" if prefix else "[0-9]+"

            series = selector([STEP], {**scope, "rank=~": matcher})
            matches = f"group by (rank) (present_over_time({series}[{end - start + 1}ms]))"
            # Bound even an empty-prefix result at the database.
            rows = self.prom.vector(f'bottomk({limit + 1}, label_value({matches}, "rank"))', end)
            ranks = sorted({row["metric"]["rank"] for row in rows}, key=lambda rank: (rank != prefix, int(rank), rank))
            return {"ranks": ranks[:limit], "more": len(ranks) > limit}

        return self.rank_lookup.get(key, 10, load)

    def kde_rows(self, metrics, scope, start, end, step, filters):
        rank = filters["rank"]
        key = ("step", tuple(sorted(scope.items())), start, end, step, rank)

        def load_stamps():
            matchers = {**scope, "rank": rank}
            series = selector([STEP], matchers)
            windows = self.coverage_ranks.step_windows(series, start, end, step)
            return sorted(
                {
                    stamp
                    for left, right in windows
                    for _, _, stamp, value in self.prom.rows([STEP], matchers, left, right)
                    if value == step
                }
            )

        # Retries may be hours apart. Read only their stored sample timestamps.
        for stamp in self.rank_lookup.get(key, 10, load_stamps):
            yield from self.prom.rows(metrics, {**scope, **filters}, stamp, stamp)

    def kde_options(self, scope, start, end, step, kind, rank):
        filters = {"operator_kind": kind, "operator_scope": "stream", "rank": str(rank)}
        rows = self.kde_rows([OP_STEP], scope, start, end, step, filters)
        selected = (labels for _, labels, _, value in rows if value == step and labels.get("operator_type"))
        choices = sorted({(labels.get("stream", ""), labels["operator_type"]) for labels in selected})
        return {
            "choices": [{"stream": stream, "operator": operator} for stream, operator in choices],
        }

    def kde(self, scope, start, end, step, kind, rank, name):
        filters = {"rank": str(rank), "operator_kind": kind, "operator_scope": "stream", "operator_type": name}
        metrics = [OP_STEP, OP_CALLS, CLUSTER + "count", *(CLUSTER + suffix for suffix in CLUSTER_FIELDS)]
        rows = list(self.kde_rows(metrics, scope, start, end, step, filters))
        stamps = {}
        for metric, labels, stamp, value in rows:
            if metric == OP_STEP and value == step:
                key = frozenset(labels.items())
                stamps[key] = max(stamp, stamps.get(key, stamp))
        results = defaultdict(lambda: {"clusters": defaultdict(dict)})
        for metric, labels, stamp, value in rows:
            if metric == OP_STEP:
                continue
            labels = dict(labels)
            cluster = labels.pop("cluster", None)
            key = frozenset(labels.items())
            if stamps.get(key) != stamp:
                continue
            result = results[key]
            if metric == OP_CALLS:
                result["calls"] = int(value)
            elif metric == CLUSTER + "count":
                result["count"] = int(value)
            elif cluster is not None:
                field = CLUSTER_FIELDS[metric.removeprefix(CLUSTER)]
                result["clusters"][cluster][field] = int(value) if field == "calls" else value * 1000
        profiles = []
        for key, result in results.items():
            labels = dict(key)
            calls = result.get("calls")
            clusters = [
                {"id": cluster, "share": row["calls"] / calls if calls else None, **row}
                for cluster, row in result["clusters"].items()
                if set(row) == set(CLUSTER_FIELDS.values())
            ]
            if clusters:
                profiles.append(
                    {
                        "device": labels.get("device", ""),
                        "stream": labels.get("stream", ""),
                        "name": labels.get("operator_name", ""),
                        "execution": labels.get("execution_type", ""),
                        "comm_group": labels.get("comm_group", ""),
                        "calls": calls,
                        "count": result.get("count"),
                        "clusters": sorted(clusters, key=lambda row: (row["p50"], row["id"])),
                    }
                )
        return sorted(
            profiles, key=lambda row: (row["device"], row["stream"], row["name"], row["execution"], row["comm_group"])
        )
