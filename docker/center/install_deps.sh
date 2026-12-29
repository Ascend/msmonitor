#!/bin/sh
# Match deploy/center/Dockerfile, installing into the release images' Python path.
set -eu
if [ -d wheelhouse ]; then
    wheels=wheelhouse
else
    wheels=$(mktemp -d)
    download_dir=$wheels
    trap 'rm -rf "$download_dir"' EXIT
    download() {
        python3 -m pip --isolated download --disable-pip-version-check --no-cache-dir \
            --only-binary=:all: --timeout 20 --retries 2 --index-url "$1" \
            --dest "$wheels" -r requirements.txt
    }
    if ! download "$PIP_INDEX_URL"; then
        if [ -z "${PIP_FALLBACK_INDEX_URL:-}" ] || [ "$PIP_INDEX_URL" = "$PIP_FALLBACK_INDEX_URL" ]; then
            echo "Python wheel download failed. Set PIP_INDEX_URL or supply a complete wheelhouse." >&2
            exit 1
        fi
        echo "Primary PyPI index failed. Retrying with the configured fallback index." >&2
        wheels=$(mktemp -d "$wheels/fallback.XXXXXX")
        download "$PIP_FALLBACK_INDEX_URL"
    fi
fi
python3 -m pip --isolated install --target=/opt/python --ignore-installed --disable-pip-version-check \
    --no-cache-dir --only-binary=:all: --no-index --find-links="$wheels" -r requirements.txt
