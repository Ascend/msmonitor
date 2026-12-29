"""Validate synthetic dashboard queries through the Grafana proxy. Preserve failures as records."""

import base64
import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import query_bench
from workload import COMMUNICATION, KERNEL, OPERATORS, RANGES, groups, levels


def arguments(job):
    return SimpleNamespace(**job, steps=job["last"], kernel=KERNEL, communication=COMMUNICATION)


def cases(job):
    args = arguments(job)
    selected = levels(job)
    if "l1" in selected:
        yield "overview", {}
    if "l2" in selected or "l3" in selected:
        yield "groups", {}
    if "l2" in selected:
        yield from query_bench.l2_cases(args)
    if "l3" in selected:
        yield "operator-trend-options", {}
        yield from query_bench.l3_cases(args)
        for kind, name in (("Kernel", "FlashAttentionScore"), ("Communication", COMMUNICATION)):
            options = dict(step=args.last, rank=0, kind=kind)
            yield "kde-options", options
            yield "kde", dict(options, operator=name)


def case_name(path, options):
    return f"{path}-{options['kind']}" if options.get("kind") else path


def snapshot(root, job, name):
    suffix = "" if name == "overview" else "-" + name
    return root / f"{job['job']}{suffix}.json"


def valid_groups(job, result):
    expected = {}
    for rank in range(job["ranks"]):
        for kind, group in groups(rank, job["per_node"]).items():
            expected.setdefault((kind, group), []).append(rank)
    actual = {(g["type"], g["id"]): g["ranks"] for g in result}
    return len(result) == len(expected) and expected == actual


def valid_kde(path, options, result):
    choices = {
        (name, stream) for kind, name, _, streams, _ in OPERATORS if kind == options["kind"] for stream in streams
    }
    if path == "kde-options":
        return {(c["operator"], c["stream"]) for c in result["choices"]} == choices
    streams = {stream for name, stream in choices if name == options["operator"]}
    profiles = result["profiles"]
    return (
        len(profiles) == len(streams)
        and {p["stream"] for p in profiles} == streams
        and all(
            p["count"] == len(p["clusters"]) == 2
            and p["calls"] == sum(c["calls"] for c in p["clusters"]) == 100
            and all(0 < c["min"] <= c["p50"] <= c["p99"] <= c["max"] for c in p["clusters"])
            for p in profiles
        )
    )


def valid(job, path, options, result):
    if not isinstance(result, dict) or result.get("partial") or result.get("error"):
        return False
    if path == "overview":
        rows = result["rows"]
        return len(rows) == job["last"] and all(
            r["step"] == i and r["count"] == job["ranks"] for i, r in enumerate(rows, 1)
        )
    if path == "rank-search":
        return result["ranks"] == [str(i) for i in range(min(20, job["ranks"]))] and result["more"] == (
            job["ranks"] > 20
        )
    if path == "groups":
        return valid_groups(job, result["groups"])
    if path in ("kde-options", "kde"):
        return valid_kde(path, options, result)
    if not query_bench.valid(arguments(job), path, options, result):
        return False
    if path in ("operator-rank-options", "operator-trend-options"):
        return all(name in result["operators"][kind] for kind, name, *_ in OPERATORS)
    if path in ("ranges", "coverage-duration"):
        names = {r[1] for r in RANGES} if path == "ranges" else set(query_bench.COVERAGE_FIELDS)
        return all(row["series"][0].keys() == names for row in result["rows"])
    return True


def grafana_request(path):
    url = f"http://127.0.0.1:{os.environ['GRAFANA_PORT']}/api/{path}"
    auth = base64.b64encode(b"admin:admin").decode()
    return Request(url, headers={"Authorization": "Basic " + auth})


def proxy_timeout():
    # Only expose the effective timeout from Grafana's admin settings.
    with urlopen(grafana_request("admin/settings"), timeout=10) as response:
        return int(json.load(response)["dataproxy"]["timeout"])


def query(job, run, path, options, root):
    name = case_name(path, options)
    end = job["end"] + 1 + run
    params = {"job": job["job"], "from": job["start"], "to": end}
    for key, value in options.items():
        params[key] = json.dumps(value) if isinstance(value, (list, dict)) else value
    req = grafana_request(f"datasources/proxy/uid/msmonitor-summary/summary/{path}?{urlencode(params)}")
    record = dict(run=run, job=job["job"], case=name, ranks=job["ranks"], start=job["start"], end=end)
    t = time.monotonic()
    try:
        with urlopen(req, timeout=int(os.environ.get("BENCH_API_TIMEOUT", "210"))) as response:
            body = response.read()
        record["seconds"] = round(time.monotonic() - t, 4)
        data = json.loads(body)
        record.update(n=len(data.get("rows", [])), valid=valid(job, path, options, data))
        if not record["valid"]:
            record["error"] = data.get("error") or "incomplete result"
        if run == 0:
            snapshot(root, job, name).write_text(json.dumps(data["rows"] if path == "overview" else data))
    except Exception as exc:
        record.update(valid=False, error=str(exc), seconds=round(time.monotonic() - t, 4))
    return record


def main():
    with open(sys.argv[1], encoding="utf-8") as source:
        jobs = [json.loads(line) for line in source]
    for i in range(int(sys.argv[2])):
        for job in jobs[:: (-1) ** i]:
            for path, options in cases(job):
                print(json.dumps(query(job, i, path, options, Path(sys.argv[3]))), flush=True)


if __name__ == "__main__":
    main()
