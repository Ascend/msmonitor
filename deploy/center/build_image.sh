#!/usr/bin/env bash
set -euo pipefail

center_dir=$(cd "$(dirname "$0")" && pwd)
image=${1:-msmonitor-center:beta}
target=${2:-visualization}

docker build --target "$target" \
  --build-arg "DEBIAN_MIRROR_URL=${DEBIAN_MIRROR_URL:-https://deb.debian.org}" \
  --build-arg "PIP_INDEX_URL=${PIP_INDEX_URL:-https://pypi.org/simple}" \
  --build-arg "PIP_FALLBACK_INDEX_URL=${PIP_FALLBACK_INDEX_URL:-}" \
  -t "$image" "$center_dir"
