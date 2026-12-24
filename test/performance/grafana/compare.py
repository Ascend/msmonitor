"""Compare two Grafana runs with identical synthetic inputs."""

import json
import sys
from pathlib import Path
from statistics import median

from query_bench import equivalent
from scale import case_name, cases, snapshot
from scale_report import load, measurements


def measure(root, job):
    api = [r for r in load(root / "api.jsonl") if r["job"] == job["job"]]
    pages = root / "pages.jsonl"
    ui = [p for p in load(pages) if p["spec"].split("/")[0] == job["job"]] if pages.exists() else []
    config = root / "config.json"
    if config.exists():
        counts = json.loads(config.read_text())
    elif "level" not in job:  # L1 runs created before the multi-level benchmark
        counts = dict(runs=len(api), pages=len(ui))
    else:
        raise ValueError(f"missing {config}")
    results = {}
    for name, values, n, complete in measurements(job, api, ui, **counts):
        if not complete or not values:
            raise ValueError(f"invalid measurements for {root}/{job['job']} {name}")
        results[name] = n, median(values)
    return results


def compare(before, after):
    jobs = load(before / "jobs.jsonl")
    if not jobs or jobs != load(after / "jobs.jsonl"):
        raise ValueError("different datasets, check --level, --end, --steps, --ranks and --seed")
    lines = ["|卡数|测量项|轮次|原版秒|当前秒|耗时降幅|加速比|", "|---:|---|---:|---:|---:|---:|---:|"]
    for job in jobs:
        old = measure(before, job)
        new = measure(after, job)
        if old.keys() != new.keys():
            raise ValueError("different measurements")
        for path, options in cases(job):
            name = case_name(path, options)
            rows = [json.loads(snapshot(root, job, name).read_text()) for root in (before, after)]
            if not equivalent(*rows):
                raise ValueError(f"{name} result mismatch for {job['job']}")
        for name, (n, a) in old.items():
            m, b = new[name]
            if n != m:
                raise ValueError("different number of runs")
            ratio = f"{(1 - b / a):.1%}|{a / b:.2f}×" if a and b else "-|-"
            lines.append(f"|{job['ranks']}|{name}|{n}|{a:.4f}|{b:.4f}|{ratio}|")
    return "\n".join(lines)


if __name__ == "__main__":
    print(compare(Path(sys.argv[1]), Path(sys.argv[2])))
