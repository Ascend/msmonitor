"""Static L1 overview via the real Grafana proxy. Preserve failures as records."""

import base64
import json
import os
import sys
import time
from urllib.request import Request, urlopen


def query(job, run):
    end = job["end"] + 1 + run
    start = job["start"]
    url = (
        f"http://127.0.0.1:{os.environ['GRAFANA_PORT']}/api/datasources/proxy/"
        f"uid/msmonitor-summary/summary/overview?job={job['job']}&from={start}&to={end}"
    )
    auth = base64.b64encode(b"admin:admin").decode()
    req = Request(url, headers={"Authorization": "Basic " + auth})
    record = dict(run=run, job=job["job"], ranks=job["ranks"], start=start, end=end)
    t = time.monotonic()
    try:
        with urlopen(req, timeout=90) as response:
            body = response.read()
        record["seconds"] = round(time.monotonic() - t, 4)
        data = json.loads(body)
        rows = data["rows"]
        record.update(
            n=len(rows),
            valid=not data.get("partial")
            and len(rows) == job["last"]
            and all(r["step"] == i and r["count"] == job["ranks"] for i, r in enumerate(rows, 1)),
        )
        if run == 0:
            with open(f"{sys.argv[3]}/{job['job']}.json", "w", encoding="utf-8") as f:
                json.dump(rows, f)
    except Exception as exc:
        record.update(valid=False, error=str(exc), seconds=round(time.monotonic() - t, 4))
    return record


def main():
    with open(sys.argv[1], encoding="utf-8") as source:
        jobs = [json.loads(line) for line in source]
    for i in range(int(sys.argv[2])):
        for job in jobs[:: (-1) ** i]:
            print(json.dumps(query(job, i)), flush=True)


if __name__ == "__main__":
    main()
