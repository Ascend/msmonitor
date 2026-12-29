#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
image=${CENTER_IMAGE:-}
ranks=""
level=l1
usage() {
    echo "Usage: bash run.sh --image CENTER_IMAGE [--mode demo|performance] [--backend current|image]"
    echo "       [--level l1|l2|l3|all]  (default l1)"
    echo "       [--port 28300] [--ranks '128 1024 ...'] [--steps 100] [--seed 42] [--end UNIX_MS]"
    echo "       [--runs 3] [--pages 1]  (0 pages for API only)"
    echo "       [--period-ms 12292]  (milliseconds per training Step)"
    echo "Client timeouts in seconds: BENCH_API_TIMEOUT (210), BENCH_PAGE_TIMEOUT (300)"
    echo "Optional limits: BENCH_CPUS, BENCH_MEMORY"
}
steps=100
period_ms=12292
runs=3
pages=1
backend=current
mode=performance
end=$(($(date +%s%3N) - 120000))
seed=42
export BENCH_API_TIMEOUT=${BENCH_API_TIMEOUT:-210}
export BENCH_PAGE_TIMEOUT=${BENCH_PAGE_TIMEOUT:-300}
export GRAFANA_PORT=${GRAFANA_PORT:-28300}
while (($#)); do
    if [[ $1 == --help ]]; then usage; exit 0; fi
    if (( $# < 2 )); then usage >&2; exit 2; fi
    case "$1" in
        --image) image=$2 ;;
        --mode) mode=$2 ;;
        --level) level=$2 ;;
        --scenario) [[ $2 == scale ]] || exit 2 ;;
        --ranks) ranks=$2 ;;
        --steps) steps=$2 ;;
        --period-ms) period_ms=$2 ;;
        --end) end=$2 ;;
        --runs) runs=$2 ;;
        --pages) pages=$2 ;;
        --seed) seed=$2 ;;
        --backend) backend=$2 ;;
        --port) export GRAFANA_PORT=$2 ;;
        *) echo "Unknown option $1" >&2; exit 2 ;;
    esac
    shift 2
done
if [[ $mode == demo ]]; then
    ranks=${ranks:-16}
else
    ranks=${ranks:-"128 1024 2048 2049 4096 8192 10240"}
fi
if [[ ! $level =~ ^(l1|l2|l3|all)$ || -z $image || ! $runs =~ ^[1-9][0-9]*$ || ! $pages =~ ^(0|[1-9][0-9]*)$ ||
      ! $GRAFANA_PORT =~ ^[1-9][0-9]*$ || ! $steps =~ ^[1-9][0-9]*$ ||
      ! $end =~ ^[1-9][0-9]*$ || ! $period_ms =~ ^[1-9][0-9]*$ || ! $seed =~ ^-?[0-9]+$ ||
      ! $ranks =~ ^[1-9][0-9]*(\ [1-9][0-9]*)*$ ||
      ( $mode != performance && $mode != demo ) || ( $mode == demo && $ranks == *" "* ) ]]; then
    usage >&2
    exit 2
fi
for name in BENCH_API_TIMEOUT BENCH_PAGE_TIMEOUT; do
    # Playwright timers use signed 32-bit milliseconds.
    if [[ ! ${!name} =~ ^[1-9][0-9]{0,6}$ ]] || (( ${!name} > 2147483 )); then
        echo "$name must be an integer between 1 and 2147483 seconds" >&2
        exit 2
    fi
done
levels=("$level")
if [[ $level == all ]]; then levels=(l1 l2 l3); fi
read -ra sizes <<< "$ranks"
if [[ $(printf '%s\n' "${sizes[@]}" | sort -u | wc -l) != ${#sizes[@]} ]]; then
    echo "Duplicate Rank count" >&2
    exit 2
fi
if [[ $mode == performance && $pages != 0 ]]; then
    node -e 'const c=require("playwright-core").chromium; c.launch().then(b=>b.close())' || exit 1
fi
[[ $backend == current || $backend == image ]] || exit 2
mkdir -p runs
out=$(mktemp -d "runs/$backend-XXXXXXXX")
echo "Output $out"
mount=()
if [[ $backend == current ]]; then
    # Older reference images still launch the dashboard backend as a script.
    printf 'from query.server import main\nif __name__ == "__main__":\n    main()\n' > "$out/server.py"
    mount=(-v "$(realpath ../../../deploy/center/query):/app/query:ro" -e PYTHONPATH=/app
           -v "$(realpath "$out/server.py"):/opt/msmonitor-visualization/backend/server.py:ro")
fi
host=http://127.0.0.1:$GRAFANA_PORT
limits=()
if [[ -n ${BENCH_CPUS:-} ]]; then limits+=(--cpus "$BENCH_CPUS"); fi
if [[ -n ${BENCH_MEMORY:-} ]]; then limits+=(--memory "$BENCH_MEMORY"); fi
cid=$(docker run -d --rm "${limits[@]}" -p "127.0.0.1:$GRAFANA_PORT:3000" \
    -e "MSMONITOR_GRAFANA_PUBLIC_ORIGIN=$host" "${mount[@]}" "$image" --remote-write-url http://127.0.0.1:28443)
trap 'docker stop "$cid" >/dev/null' EXIT
docker inspect "$cid" --format '{{.Image}} {{.HostConfig.NanoCpus}} {{.HostConfig.Memory}}' > "$out/environment.txt"
docker exec "$cid" sh -ec '
    cd /app/query 2>/dev/null || cd /opt/msmonitor-visualization/backend
    sha256sum ./*.py
    for file in /opt/msmonitor-visualization/plugins/msmonitor-step-panel/module.js /app/visualization.py; do
        if [ -r "$file" ]; then sha256sum "$file"; else echo "unavailable  $file"; fi
    done
' >> "$out/environment.txt"
docker cp workload.py "$cid:/tmp/workload.py"
docker cp generate.py "$cid:/tmp/generate.py"
for i in {1..90}; do
    if curl -fs "$host/api/health" > "$out/health.json"; then break; fi
    sleep 1
done
curl -fsS "$host/api/health" >/dev/null
proxy_timeout=$(python3 -c 'from scale import proxy_timeout; print(proxy_timeout())') || {
    echo "Warning: could not verify Grafana data proxy timeout" >&2
    proxy_timeout=unknown
}
{
    echo "backend=$backend"
    echo "grafana_dataproxy_timeout_seconds=$proxy_timeout"
    echo "api_timeout_seconds=$BENCH_API_TIMEOUT"
    echo "page_timeout_seconds=$BENCH_PAGE_TIMEOUT"
} >> "$out/environment.txt"
generate() {
    docker exec "$cid" python /tmp/generate.py --import-local --level "$level" --job "s$1" --ranks "$1" \
        --period-ms "$period_ms" --seed "$seed" "${@:2}"
}
for n in "${sizes[@]}"; do
    echo "Importing $level, $n ranks, $steps steps"
    generate "$n" --steps "$steps" --end "$end" --beats 0 | tee -a "$out/jobs.jsonl"
done
echo "Checking stored series and sample counts"
docker cp readback.py "$cid:/tmp/readback.py"
docker exec -i "$cid" python /tmp/readback.py < "$out/jobs.jsonl" | tee "$out/readback.jsonl"
if [[ $mode == demo ]]; then
    generate "$ranks" --heartbeat-only
    start=$(python3 -c 'import json,sys;print(json.load(sys.stdin)["start"])' < "$out/jobs.jsonl")
    for dashboard in "${levels[@]}"; do
        url="$host/d/msmonitor-$dashboard?var-job=s$ranks&from=$start&to=$((end+1))&refresh=off"
        if [[ $dashboard == l3 ]]; then url+="&var-step=$steps"; fi
        echo "$url"
    done
    echo "Ctrl+C to stop"
    while sleep 15; do generate "$ranks" --heartbeat-only --beats 1 >/dev/null; done
fi
printf '{"runs":%s,"pages":%s}\n' "$runs" "$pages" > "$out/config.json"
python3 scale.py "$out/jobs.jsonl" "$runs" "$out" | tee "$out/api.jsonl"
for ((i=0; i<pages; i++)); do
    for n in "${sizes[@]}"; do
        generate "$n" --heartbeat-only --end "$(($(date +%s%3N)-2000))" >> "$out/beats.jsonl"
        sleep 4
        specs=""
        for dashboard in "${levels[@]}"; do specs+="s$n/$steps/$dashboard,"; done
        echo "Browser run $((i+1)) ${specs%,}"
        PAGE_RUN=$i node browser.cjs "$out/jobs.jsonl" "${specs%,}" >> "$out/pages.jsonl"
    done
done
python3 scale_report.py "$out" "$runs" "$pages"
