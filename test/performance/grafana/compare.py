"""Compare two static L1 runs with identical synthetic inputs."""

import json
import sys
from pathlib import Path
from statistics import median

from scale_report import load, page_times


def measure(root, job):
    api = [r for r in load(root / "api.jsonl") if r["job"] == job["job"]]
    pages = root / "pages.jsonl"
    ui = [page_times(p, job) for p in load(pages) if p["spec"].split("/")[0] == job["job"]] if pages.exists() else []
    if not api or not all(r["valid"] for r in api) or not all(ui):
        raise ValueError(f"invalid measurements for {root}/{job['job']}")
    return (len(api), len(ui)), [median(r["seconds"] for r in api)] + [median(col) for col in zip(*ui)]


def compare(before, after):
    jobs = load(before / "jobs.jsonl")
    if jobs != load(after / "jobs.jsonl"):
        raise ValueError("different datasets, check --end, --steps, --ranks and --seed")
    lines = ["|卡数|测量项|轮次|原版秒|当前秒|耗时降幅|加速比|", "|---:|---|---:|---:|---:|---:|---:|"]
    names = ("单独 overview", "首屏", "页面 overview", "rank-trend", "recent", "nodes")
    for job in jobs:
        rows = [json.loads((root / (job["job"] + ".json")).read_text()) for root in (before, after)]
        if rows[0] != rows[1]:
            raise ValueError(f"overview result mismatch for {job['job']}")
        n, old = measure(before, job)
        m, new = measure(after, job)
        if n != m:
            raise ValueError("different number of runs")
        for i, (a, b) in enumerate(zip(old, new)):
            ratio = f"{(1 - b / a):.1%}|{a / b:.2f}×" if a and b else "-|-"
            lines.append(f"|{job['ranks']}|{names[i]}|{n[int(i > 0)]}|{a:.4f}|{b:.4f}|{ratio}|")
    return "\n".join(lines)


if __name__ == "__main__":
    print(compare(Path(sys.argv[1]), Path(sys.argv[2])))
