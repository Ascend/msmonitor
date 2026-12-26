"""Check per-series labels and sample counts in an isolated Center before timing."""

import json
import sys
import time
from collections import Counter
from functools import partial
from types import SimpleNamespace
from urllib.parse import urlencode
from urllib.request import urlopen

from generate import METRICS, batches, node_ip, rows


def key(metric):
    return tuple(sorted(metric.items()))


def expected_counts(job, ranks):
    # One Step and one beat suffice to recover the complete label sets for this batch.
    args = SimpleNamespace(**job, steps=int(bool(job["last"])), period_ms=job["period"])
    args.beats = int(bool(job["beats"]))
    counts = {}
    for row in rows(args, ranks):
        metric = row["metric"]
        name = metric["__name__"]
        n = job["beats"] if name.endswith("_heartbeat") else job["last"]
        counts[key(metric)] = 1 if name == "msmonitor_comm_group_member" else n
    return counts


def export_url(job, ranks=None):
    start = job["start"]
    names = list(METRICS) if job["last"] else []
    if job["last"] and job["level"] != "l1":
        names.extend(["comm_group_member", "range_.*", "activity_coverage_ratio", "operator_.*"])
    if job["beats"]:
        start = min(start, job["end"] - (job["beats"] - 1) * job["beat_ms"])
        names.extend(["process_heartbeat", "rank_heartbeat"])
    batched = ranks is not None and len(ranks) < job["ranks"]
    filters = [f'job_name="{job["job"]}"', '__name__=~"msmonitor_(' + "|".join(names) + ')"']
    if batched:
        filters.append('rank=~"' + "|".join(map(str, ranks)) + '"')
    selectors = ["{" + ",".join(filters) + "}"]
    if batched and job["beats"]:
        nodes = [node_ip(r // job["per_node"]) for r in ranks if r % job["per_node"] == 0]
        if nodes:
            ips = "|".join(nodes).replace(".", "[.]")
            selectors.append(f'msmonitor_process_heartbeat{{{filters[0]},node_ip=~"{ips}"}}')
    params = urlencode({"match[]": selectors, "start": start, "end": job["end"] + 1}, doseq=True)
    return "http://127.0.0.1:8481/select/10/prometheus/api/v1/export?" + params


def check_batch(job, ranks):
    expected = expected_counts(job, ranks)
    url = export_url(job, ranks)
    for attempt in range(15):
        counts = Counter()
        with urlopen(url, timeout=90) as response:
            for row in response:
                data = json.loads(row)
                counts[key(data["metric"])] += len(data["values"])
        if counts == expected:
            return len(counts), sum(counts.values())
        if attempt < 14:
            time.sleep(2)
    raise ValueError(
        f"incomplete import for {job['job']} ranks {ranks}: {sum(counts.values())}/{sum(expected.values())} samples, "
        f"{len(counts)}/{len(expected)} series"
    )


def readback(job):
    series = samples = 0
    # The full L3 label set for 10k ranks would otherwise occupy several GiB.
    for i, (n, m) in enumerate(batches(job["ranks"], partial(check_batch, job)), 1):
        series += n
        samples += m
        if i % 4 == 0:
            print(f"{job['job']} verified {samples:,}/{job['samples']:,} samples", file=sys.stderr, flush=True)
    if series != job["series"] or samples != job["samples"]:
        raise ValueError(f"inconsistent manifest for {job['job']}")
    return dict(job=job["job"], series=series, samples=samples)


if __name__ == "__main__":
    for line in sys.stdin:
        print(json.dumps(readback(json.loads(line))), flush=True)
