"""Verify Step and heartbeat sample counts in an isolated Center."""

import json
import sys
import time
from collections import Counter
from urllib.parse import urlencode
from urllib.request import urlopen

from generate import METRICS, node_ip


def expected_counts(job):
    counts = {}
    for rank in range(job["ranks"]):
        if job["last"]:
            for name in METRICS:
                counts["msmonitor_" + name, str(rank), None] = job["last"]
        if job["beats"]:
            ip = node_ip(rank // job["per_node"])
            counts["msmonitor_process_heartbeat", None, ip] = job["beats"]
            counts["msmonitor_rank_heartbeat", str(rank), ip] = job["beats"]
    return counts


def export_url(job):
    start = job["start"]
    names = list(METRICS) if job["last"] else []
    if job["beats"]:
        start = min(start, job["end"] - (job["beats"] - 1) * job["beat_ms"])
        names.extend(["process_heartbeat", "rank_heartbeat"])
    selector = '{job_name="' + job["job"] + '",__name__=~"msmonitor_(' + "|".join(names) + ')"}'
    params = urlencode({"match[]": selector, "start": start, "end": job["end"] + 1})
    return "http://127.0.0.1:8481/select/10/prometheus/api/v1/export?" + params


def readback(job):
    expected = expected_counts(job)
    if len(expected) != job["series"] or sum(expected.values()) != job["samples"]:
        raise ValueError(f"inconsistent manifest for {job['job']}")
    url = export_url(job)
    for attempt in range(15):
        counts = Counter()
        with urlopen(url, timeout=90) as response:
            for row in response:
                data = json.loads(row)
                metric = data["metric"]
                key = metric["__name__"], metric.get("rank"), metric.get("node_ip")
                counts[key] += len(data["values"])
        if counts == expected:
            return dict(job=job["job"], series=len(counts), samples=sum(counts.values()))
        if attempt < 14:
            time.sleep(2)
    raise ValueError(
        f"incomplete import for {job['job']}: {sum(counts.values())}/{job['samples']} samples, "
        f"{len(counts)}/{job['series']} series"
    )


if __name__ == "__main__":
    for line in sys.stdin:
        print(json.dumps(readback(json.loads(line))), flush=True)
