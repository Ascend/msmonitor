"""Validate Grafana responses and summarize successful measurements only."""

import json
import sys
from pathlib import Path
from statistics import median

from scale import case_name, cases, valid
from workload import levels

PATHS = ("overview", "rank-trend", "recent", "nodes")


def load(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def page_level(page):
    parts = page.get("spec", "").split("/")
    return parts[2] if len(parts) > 2 else "l1"


def page_cases(job, level):
    if level == "l1":
        return {path: (path, {}) for path in PATHS}
    expected = {case_name(p, opts): (p, opts) for p, opts in cases({**job, "level": level})}
    if level == "l3":
        # The dashboard also loads the Step picker and the default Rank for KDE.
        expected["overview"] = ("overview", {})
        expected["rank-search"] = ("rank-search", {})
    return expected


def valid_l1(requests, job):
    overview, trend, recent, nodes = (requests[p] for p in PATHS)
    return (
        overview.get("min") == overview.get("max") == job["ranks"]
        and overview.get("n") == trend.get("n") == job["last"]
        and overview.get("last") == trend.get("last") == recent.get("step") == job["last"]
        and nodes.get("online") == job["nodes"]
        and nodes.get("ranks") == job["ranks"]
    )


def page_times(page, job):
    if page.get("failure") or page["errors"] or not page.get("ms"):
        return None
    level = page_level(page)
    expected = page_cases(job, level)
    starts, requests = {}, {}
    for row in page["requests"]:
        name = case_name(row["path"], row)
        if row.get("error") or row["code"] != 200 or "done" not in row:
            return None
        if name not in expected:
            continue
        if row["job"] != job["job"]:
            return None
        # Progressive L2 queries can return multiple partial responses before completion.
        starts.setdefault(name, row["at"])
        requests[name] = row
    if requests.keys() != expected.keys() or any(r.get("partial") for r in requests.values()):
        return None
    if level == "l1":
        if not valid_l1(requests, job):
            return None
    else:
        try:
            if not all(valid(job, path, opts, requests[name]["data"]) for name, (path, opts) in expected.items()):
                return None
        except (KeyError, TypeError, ValueError, IndexError, AttributeError):
            return None
    return [page["ms"] / 1000] + [(requests[p]["done"] - starts[p]) / 1000 for p in expected]


def measurements(job, api, ui, runs, pages):
    for path, options in cases(job):
        name = case_name(path, options)
        records = [a for a in api if a["job"] == job["job"] and a.get("case", "overview") == name]
        values = [a["seconds"] for a in records if a["valid"]]
        complete = sorted(a["run"] for a in records) == list(range(runs)) and len(values) == runs
        yield f"API {name}", values, runs, complete
    if not pages:
        return
    for level in levels(job):
        records = [p for p in ui if p["spec"].split("/")[0] == job["job"] and page_level(p) == level]
        loads = [page_times(p, job) for p in records]
        complete = len(loads) == pages and all(loads)
        for i, label in enumerate(("首屏", *page_cases(job, level))):
            yield f"{level.upper()} {label}", [row[i] for row in loads if row], pages, complete


def summarize(root, runs, pages):
    api = load(root / "api.jsonl")
    ui = load(root / "pages.jsonl") if pages else []
    jobs = load(root / "jobs.jsonl")
    report = [
        f"# Grafana 静态测试 · {jobs[0].get('level', 'l1').upper()} · {jobs[0]['last']} 步",
        "",
        "各项耗时取有效轮次的中位数。页面内接口并发请求，渐进查询从首次请求计至完整响应。",
        "",
        "|卡数|测量项|有效轮次|耗时（秒）|",
        "|---:|---|---:|---:|",
    ]
    success = True
    for job in jobs:
        for name, values, count, complete in measurements(job, api, ui, runs, pages):
            success &= complete
            seconds = f"{median(values):.4f}" if values else "-"
            status = "" if complete else " 失败"
            report.append(f"|{job['ranks']}|{name}|{len(values)}/{count}{status}|{seconds}|")
    text = "\n".join(report) + "\n"
    print(text)
    (root / "report.md").write_text(text)
    return success


if __name__ == "__main__":
    sys.exit(0 if summarize(Path(sys.argv[1]), int(sys.argv[2]), int(sys.argv[3])) else 1)
