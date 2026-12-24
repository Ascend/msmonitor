"""Check L2/L3 on a static, fully reported job inside a disposable Center."""

import argparse
import json
import math
from contextlib import nullcontext
from time import perf_counter
from urllib.parse import urlencode
from urllib.request import ProxyHandler, build_opener

LOCAL_HTTP = build_opener(ProxyHandler({}))
COVERAGE_FIELDS = ("kernel_active", "communication", "overlap", "uncovered_communication", "observed_free")


def http_query(job, start, end, path, options):
    params = {"job": job, "from": start, "to": end}
    for key, value in options.items():
        params[key] = json.dumps(value) if isinstance(value, (list, dict)) else value
    url = f"http://127.0.0.1:19103/summary/{path}?{urlencode(params)}"
    with LOCAL_HTTP.open(url, timeout=180) as response:
        return json.load(response)


def equivalent(a, b):
    if isinstance(a, dict):
        return isinstance(b, dict) and a.keys() == b.keys() and all(equivalent(v, b[k]) for k, v in a.items())
    if isinstance(a, list):
        return isinstance(b, list) and len(a) == len(b) and all(equivalent(x, y) for x, y in zip(a, b))
    if isinstance(a, bool) or isinstance(b, bool):
        return a is b
    if isinstance(a, float) and isinstance(b, float):
        return math.isclose(a, b, rel_tol=1e-10, abs_tol=1e-9)
    return a == b


def requested_operators(args):
    return {"Kernel": [args.kernel], "Communication": [args.communication]}


def l2_cases(args):
    yield "ranges", {}
    yield "coverage-duration", {}
    yield "coverage-ranks", {"step": args.last}


def l3_cases(args):
    operators = requested_operators(args)
    yield "operator-rank-options", {"step": args.last}
    yield "operator-ranks", {"step": args.last, "operators": operators}
    for kind, names in operators.items():
        yield "operator-trends", {"operators": names, "kind": kind}


def cases(args):
    yield from l2_cases(args)
    yield from l3_cases(args)


def valid_duration(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value < math.inf


def valid_integer(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def matches_integer(value, expected):
    return valid_integer(value) and value == expected


def valid_rank_row(row, operators):
    if not isinstance(row, dict) or not valid_integer(row.get("rank")):
        return False
    values = row.get("values")
    if not isinstance(values, dict):
        return False
    if operators is None:
        return all(valid_duration(values.get(field)) for field in COVERAGE_FIELDS)
    for kind, names in operators.items():
        durations = values.get(kind)
        if not isinstance(durations, dict) or not all(valid_duration(durations.get(name)) for name in names):
            return False
    return True


def valid_trend_row(row, step, ranks, operators):
    if not isinstance(row, dict) or not matches_integer(row.get("step"), step):
        return False
    series = row.get("series")
    if not isinstance(series, list) or len(series) != 1:
        return False
    values = series[0]
    if not isinstance(values, dict) or not values or not all(name in values for name in operators):
        return False
    return all(
        isinstance(stat, dict) and matches_integer(stat.get("ranks"), ranks) and valid_duration(stat.get("value"))
        for stat in values.values()
    )


def valid(args, path, options, result):
    if not isinstance(result, dict) or result.get("partial") or result.get("error"):
        return False
    if path in ("operator-rank-options", "operator-trend-options"):
        types = result.get("operators")
        return isinstance(types, dict) and all(
            isinstance(types.get(kind), list) and all(name in types[kind] for name in names)
            for kind, names in requested_operators(args).items()
        )
    rows = result.get("rows")
    if not isinstance(rows, list):
        return False
    if path.endswith("-ranks"):
        coverage = path == "coverage-ranks"
        size = 64 if coverage else 32
        operators = None if coverage else requested_operators(args)
        return (
            matches_integer(result.get("step"), args.last)
            and matches_integer(result.get("total"), args.ranks)
            and (coverage or matches_integer(result.get("reported"), args.ranks))
            and len(rows) == min(size, args.ranks)
            and all(valid_rank_row(row, operators) for row in rows)
        )
    operators = []
    if path == "operator-trends":
        operators = options.get("operators")
        if not isinstance(operators, list) or not operators or not all(isinstance(name, str) for name in operators):
            return False
    first = args.last - args.steps + 1
    return len(rows) == args.steps and all(
        valid_trend_row(row, step, args.ranks, operators) for step, row in enumerate(rows, first)
    )


def measure(args, service):
    window = args.job, args.start, args.end
    for path, options in cases(args):
        record = {"path": path, "kind": options.get("kind")}
        expected = None
        for mode in ("http", "python") if service else ("http",):
            times = []
            for _ in range(2):
                start = perf_counter()
                if mode == "http":
                    result = http_query(*window, path, options)
                else:
                    result = getattr(service, path.replace("-", "_"))(*window, **options)
                times.append(round(perf_counter() - start, 4))
                if not valid(args, path, options, result) or (
                    expected is not None and not equivalent(expected, result)
                ):
                    raise ValueError(f"Incomplete or inconsistent {mode} result for {path} {options}")
                expected = result
            record[mode] = times
        print(json.dumps(record), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--job", required=True)
    for field in ("start", "end", "ranks", "steps", "last"):
        parser.add_argument("--" + field, required=True, type=int)
    parser.add_argument("--kernel", required=True)
    parser.add_argument("--communication", required=True)
    parser.add_argument("--native", action="store_true", help="also compare with the in-process Python API")
    args = parser.parse_args()
    if args.ranks < 1 or args.steps < 1 or args.start > args.end:
        parser.error("Expected a nonempty job and time range")
    if args.native:
        from query import QueryService

        context = QueryService()
    else:
        context = nullcontext()
    with context as service:
        measure(args, service)


if __name__ == "__main__":
    main()
