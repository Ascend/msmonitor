#!/usr/bin/env bash
set -euo pipefail

case "${1:-}" in
  -h|--help)
    cat <<'HELP'
Usage: bash deploy/center/build_image.sh [IMAGE [TARGET [SYSTEM]]]
       bash deploy/center/build_image.sh -h | --help

IMAGE   Repository with optional tag (default: msmonitor-center:beta).
TARGET  Docker build stage (default: visualization). Also supports center and i8-service.
SYSTEM  Case-sensitive. Omit this argument for the original Debian build.
        ubuntu     Build Ubuntu only.
        openEuler  Build openEuler only.
        both       Build Ubuntu, then openEuler, with the same timestamp or version.

For ubuntu, openEuler and both, omit the tag or use :daily for a UTC timestamp.
Use a release tag such as :v1.0.0 or a 14-digit UTC timestamp for a fixed version.
MSMONITOR_VERSION sets the version for an untagged repository.
Custom local tags and full architecture tags require a single system.

Examples:
  bash deploy/center/build_image.sh msmonitor-center:daily visualization both
  bash deploy/center/build_image.sh msmonitor-center:v1.0.0 visualization both
  bash deploy/center/build_image.sh msmonitor-center:local visualization openEuler
HELP
    exit 0
    ;;
esac

center_dir=$(cd "$(dirname "$0")" && pwd)
image=${1:-msmonitor-center:beta}
target=${2:-visualization}

context=$center_dir
case "${3:-}" in
  "") args=(--build-arg "DEBIAN_MIRROR_URL=${DEBIAN_MIRROR_URL:-https://deb.debian.org}") ;;
  ubuntu|openEuler|both)
    context=$(cd "$center_dir/../.." && pwd)
    args=()
    export DOCKER_BUILDKIT=1

    if [[ -n ${CONTAINER_LICENSE_URL:-} ]]; then
      if [[ ! $CONTAINER_LICENSE_URL =~ ^https://[^[:space:]]+$ ]]; then
        echo "CONTAINER_LICENSE_URL must be a public HTTPS URL without spaces" >&2; exit 2
      fi
      args+=(--build-arg CONTAINER_LICENSE_URL)
    fi

    # Preserve local tags. An untagged name selects the daily build by default.
    tag=${MSMONITOR_VERSION:-daily}
    repo=$image
    if [[ ${image##*/} == *:* ]]; then
      tag=${image##*:}
      repo=${image%:*}
    fi
    version=${tag%%-*}
    if [[ -n ${MSMONITOR_VERSION:-} && $version != "$MSMONITOR_VERSION" ]]; then
      echo "Image tag conflicts with MSMONITOR_VERSION" >&2; exit 2
    fi
    release_pattern='^(v?[0-9]+\.[0-9]+\.[0-9]+|daily|[0-9]{14})$'
    if [[ $3 == both ]]; then
      # Resolve the daily timestamp once and reject tags that would overwrite one another.
      if [[ ! $tag =~ $release_pattern ]]; then
        echo "Dual builds require daily, a release version or a UTC timestamp" >&2; exit 2
      fi
      if [[ $tag == daily ]]; then tag=$(date -u +%Y%m%d%H%M%S); fi
      for system in ubuntu openEuler; do
        MSMONITOR_VERSION="$tag" bash "$center_dir/build_image.sh" "$repo" "$target" "$system"
      done
      exit 0
    fi
    dockerfile="$context/docker/center/Dockerfile.$3"
    args+=(-f "$dockerfile")
    if [[ $version =~ $release_pattern ]]; then
      branch=$(git -C "$context" symbolic-ref --quiet --short HEAD 2>/dev/null || true)
      case "${branch:-${MSMONITOR_BRANCH:-}}" in
        monitor_poc) source_tag=poc ;;
        master) source_tag=master ;;
        *) source_tag=dev ;;
      esac
      base=$(sed -n 's/^ARG BASE_IMAGE=//p' "$dockerfile")
      python_version=$(sed -n 's/^ARG PYTHON_VERSION=//p' "$dockerfile")
      base=${base##*:}
      suffix="${3/openEuler/openeuler}${base%%-*}-py$python_version"
      case "${tag#"$version"}" in
        ""|"-$suffix-$source_tag") ;;
        "-$suffix-arm64-$source_tag"|"-$suffix-amd64-$source_tag")
          suffix=${tag#*-}
          suffix=${suffix%-*}
          args+=(--platform "linux/${suffix##*-}") ;;
        *) echo "Expected $version-$suffix-$source_tag with optional architecture before the branch" >&2; exit 2 ;;
      esac
      if [[ $version == daily ]]; then version=$(date -u +%Y%m%d%H%M%S); fi
      image="$repo:$version-$suffix-$source_tag"
      args+=(--build-arg "MSMONITOR_VERSION=$version")
      echo "Building $image"
    elif [[ -n ${MSMONITOR_VERSION:-} ]]; then
      echo "Expected a release version or UTC timestamp" >&2; exit 2
    fi

    if [[ $3 == ubuntu ]]; then
      PIP_INDEX_URL=${PIP_INDEX_URL:-https://repo.huaweicloud.com/repository/pypi/simple}
      PIP_FALLBACK_INDEX_URL=${PIP_FALLBACK_INDEX_URL-https://pypi.org/simple}
      args+=(--network="${BUILD_NETWORK:-host}"
        --build-arg "PGDG_MIRROR_URL=${PGDG_MIRROR_URL:-https://mirrors.cloud.tencent.com/postgresql/repos/apt}"
        --build-arg "PGDG_FALLBACK_MIRROR_URL=${PGDG_FALLBACK_MIRROR_URL-https://apt.postgresql.org/pub/repos/apt}")
    fi
    ;;
  *) echo "Expected ubuntu, openEuler or both as the third argument" >&2; exit 2 ;;
esac

docker build --target "$target" "${args[@]}" \
  --build-arg "PIP_INDEX_URL=${PIP_INDEX_URL:-https://pypi.org/simple}" \
  --build-arg "PIP_FALLBACK_INDEX_URL=${PIP_FALLBACK_INDEX_URL:-}" \
  -t "$image" "$context"
