"""Validate static L1 measurements and summarize successful requests only."""

import json
import sys
from pathlib import Path
from statistics import median

PATHS = ("overview", "rank-trend", "recent", "nodes")


def load(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def page_times(page, job):
    if page.get("failure") or page["errors"] or not page.get("ms"):
        return None
    requests = {}
    for row in page["requests"]:
        if row["path"] in PATHS:
            requests.setdefault(row["path"], row)
    if len(requests) != 4 or any(
        r["job"] != job["job"] or r.get("error") or r.get("partial") or r["code"] != 200 or "done" not in r
        for r in requests.values()
    ):
        return None
    overview, trend, recent, nodes = (requests[p] for p in PATHS)
    if not (
        overview.get("min") == overview.get("max") == job["ranks"]
        and overview.get("n") == trend.get("n") == job["last"]
        and overview.get("last") == trend.get("last") == recent.get("step") == job["last"]
        and nodes.get("online") == job["nodes"]
        and nodes.get("ranks") == job["ranks"]
    ):
        return None
    return [page["ms"] / 1000] + [(requests[p]["done"] - requests[p]["at"]) / 1000 for p in PATHS]


def summarize(root, runs, pages):
    api = load(root / "api.jsonl")
    ui = load(root / "pages.jsonl") if pages else []
    report = [
        "# L1 静态测试",
        "",
        "耗时为有效样本的中位数，单位为秒。页面内接口并发请求。",
        "",
        "|卡数|单独 overview|有效轮次|首屏|页面 overview|rank-trend|recent|nodes|有效页面|",
        "|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    valid = True
    for job in load(root / "jobs.jsonl"):
        times = [a["seconds"] for a in api if a["job"] == job["job"] and a["valid"]]
        loads = [page_times(p, job) for p in ui if p["spec"].split("/")[0] == job["job"]]
        loads = [x for x in loads if x]
        valid &= len(times) == runs and len(loads) == pages
        cells = [job["ranks"], f"{median(times):.4f}" if times else "-", f"{len(times)}/{runs}"]
        cells.extend([f"{median(col):.3f}" for col in zip(*loads)] if loads else ["-"] * 5)
        cells.append(f"{len(loads)}/{pages}" if pages else "-")
        report.append("|" + "|".join(map(str, cells)) + "|")
    text = "\n".join(report) + "\n"
    print(text)
    (root / "report.md").write_text(text)
    return valid


if __name__ == "__main__":
    sys.exit(0 if summarize(Path(sys.argv[1]), int(sys.argv[2]), int(sys.argv[3])) else 1)
