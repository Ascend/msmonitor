# Copyright (c) 2026 Huawei Technologies Co.,Ltd.
# MindStudio is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Synthetic StepMetricReporter dimensions shared by generation and validation."""

LEVELS = ("l1", "l2", "l3")
RANGES = (("Host", "dataloader", 1, 0.04), ("Device", "forward", 2, 0.32), ("Device", "backward", 2, 0.48))
KERNEL = "MatMulV2"
COMMUNICATION = "hcom_allReduce_"
# Kind, operator type, execution type, streams, fraction of the Step per stream.
OPERATORS = (
    ("Kernel", KERNEL, "AI_CORE", ("0", "1"), 0.18),
    ("Kernel", "FlashAttentionScore", "AI_CORE", ("0",), 0.24),
    ("Communication", COMMUNICATION, "HCCL", ("2", "3"), 0.12),
    ("Communication", "hcom_reduceScatter_", "HCCL", ("2",), 0.16),
)


def levels(job):
    level = job.get("level", "l1")
    return LEVELS if level == "all" else (level,)


def groups(rank, per_node):
    node, device = divmod(rank, per_node)
    return {"tp": f"tp_{node}", "dp": f"dp_{device}"}


def l2_metrics(device, ids, durations):
    for source, name, calls, fraction in RANGES:
        labels = dict(source=source, domain="default", range_name=name)
        total = [round(ms * fraction / 1000, 9) for ms in durations]
        yield "range_time_seconds", labels, [t / calls for t in total]
        yield "range_time_sum_seconds", labels, total
        yield "range_calls", labels, [calls] * len(ids)

    # Vary the overlap across devices and Steps while keeping the time budget balanced.
    overlap = [0.18 + ((device + i) % 5) * 0.01 for i in ids]
    coverage = {
        "kernel_active": [0.6] * len(ids),
        "communication": [0.4] * len(ids),
        "overlap": overlap,
        "uncovered_communication": [0.4 - value for value in overlap],
        "observed_free": overlap,
    }
    for scope, values in coverage.items():
        yield "activity_coverage_ratio", dict(scope=scope, device=str(device)), [round(v, 2) for v in values]


def operator_metrics(labels, ids, total):
    # Two equally populated clusters centred on 0.75 and 1.25 times the mean.
    yield "operator_step_id", labels, ids
    yield "operator_calls", labels, [100] * len(ids)
    yield "operator_duration_total_seconds", labels, total
    yield "operator_cluster_count", labels, [2] * len(ids)
    for field, factor in (("mean", 1), ("min", 0.5), ("max", 1.5), ("p50", 1), ("p99", 1.48)):
        yield f"operator_duration_{field}_seconds", labels, [round(t * factor / 100, 10) for t in total]
    for index, base in enumerate((0.5, 1.0)):
        cluster = dict(labels, cluster=str(index))
        yield "operator_cluster_calls", cluster, [50] * len(ids)
        for field, delta in (("min", 0), ("max", 0.5), ("p50", 0.25), ("p99", 0.49)):
            yield f"operator_cluster_{field}_seconds", cluster, [round(t * (base + delta) / 100, 10) for t in total]


def step_metrics(level, rank, per_node, ids, durations):
    device = rank % per_node
    if level in ("l2", "all"):
        yield from l2_metrics(device, ids, durations)
    if level in ("l3", "all"):
        for kind, operator, execution, streams, fraction in OPERATORS:
            total = [round(ms * fraction / 1000, 9) for ms in durations]
            for stream in streams:
                labels = dict(
                    device=str(device),
                    stream=stream,
                    operator_scope="stream",
                    operator_kind=kind,
                    operator_type=operator,
                    execution_type=execution,
                )
                if kind == "Communication":
                    labels["comm_group"] = groups(rank, per_node)["tp"]
                yield from operator_metrics(labels, ids, total)
