ARG VM_VERSION=v1.155.0
ARG GRAFANA_IMAGE=grafana/grafana:12.2.0-ubuntu
FROM victoriametrics/vmstorage:${VM_VERSION}-cluster AS vmstorage
FROM victoriametrics/vminsert:${VM_VERSION}-cluster AS vminsert
FROM victoriametrics/vmselect:${VM_VERSION}-cluster AS vmselect
FROM victoriametrics/vmauth:${VM_VERSION} AS vmauth

FROM python:3.12-slim-bookworm AS i8-deps
ARG PIP_INDEX_URL=https://pypi.org/simple
ARG PIP_FALLBACK_INDEX_URL=
WORKDIR /build-context
COPY control/ .
RUN set -eu; \
    if [ -d wheelhouse ]; then \
        wheels=wheelhouse; \
    else \
        wheels=$(mktemp -d); \
        download_dir=$wheels; \
        trap 'rm -rf "$download_dir"' EXIT; \
        download() { \
            python -m pip --isolated download --disable-pip-version-check --no-cache-dir \
                --only-binary=:all: --timeout 20 --retries 2 --index-url "$1" \
                --dest "$wheels" -r requirements.txt; \
        }; \
        if ! download "$PIP_INDEX_URL"; then \
            if [ -z "$PIP_FALLBACK_INDEX_URL" ] || [ "$PIP_INDEX_URL" = "$PIP_FALLBACK_INDEX_URL" ]; then \
                echo "Python wheel download failed. Set PIP_INDEX_URL or supply a complete wheelhouse." >&2; \
                exit 1; \
            fi; \
            echo "Primary PyPI index failed. Retrying with the configured fallback index." >&2; \
            wheels=$(mktemp -d "$wheels/fallback.XXXXXX"); \
            download "$PIP_FALLBACK_INDEX_URL"; \
        fi; \
    fi; \
    python -m pip --isolated install --prefix=/install --ignore-installed --disable-pip-version-check \
        --no-cache-dir --only-binary=:all: --no-index --find-links="$wheels" -r requirements.txt

FROM python:3.12-slim-bookworm AS i8-service
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 UVICORN_HOST=0.0.0.0
WORKDIR /app
COPY --from=i8-deps /install/ /usr/local/
COPY control/app.py control/registry.py ./
USER 10001:10001
EXPOSE 8080
CMD ["uvicorn", "app:app", "--port", "8080", "--no-access-log", "--no-proxy-headers", "--ws", "none", "--limit-concurrency", "256", "--timeout-keep-alive", "5", "--timeout-graceful-shutdown", "15"]

FROM python:3.12-slim-bookworm AS center

ARG DEBIAN_MIRROR_URL=https://deb.debian.org
RUN sed -i -E "s|https?://deb.debian.org/|${DEBIAN_MIRROR_URL}/|g" /etc/apt/sources.list.d/debian.sources \
    && apt-get update \
    && apt-get install -y --no-install-recommends postgresql-common \
    && printf '\ncreate_main_cluster = false\n' >> /etc/postgresql-common/createcluster.conf \
    && apt-get install -y --no-install-recommends postgresql-15 haproxy tini \
    && groupadd --gid 10001 msmonitor \
    && useradd --uid 10001 --gid 10001 --no-create-home msmonitor \
    && install -d -m 0700 -o 10001 -g 10001 /data \
    && install -m 0600 -o 10001 -g 10001 /dev/null /data/.center.lock \
    && rm -rf /var/lib/apt/lists/*

COPY --from=vmstorage /vmstorage-prod /usr/local/bin/vmstorage
COPY --from=vminsert /vminsert-prod /usr/local/bin/vminsert
COPY --from=vmselect /vmselect-prod /usr/local/bin/vmselect
COPY --from=vmauth /vmauth-prod /usr/local/bin/vmauth
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 UVICORN_HOST=0.0.0.0
WORKDIR /app
COPY --from=i8-deps /install/ /usr/local/
COPY control/app.py control/registry.py control/center.py control/center_config.py control/enrollment.py control/visualization.py control/standalone-haproxy.cfg ./

USER 10001:10001
EXPOSE 8443
HEALTHCHECK --interval=10s --timeout=15s --start-period=120s CMD ["python", "/app/center.py", "healthcheck"]
ENTRYPOINT ["/usr/bin/tini", "--", "python", "/app/center.py"]

FROM ${GRAFANA_IMAGE} AS grafana
FROM center AS visualization

COPY --from=grafana /usr/share/grafana /usr/share/grafana
COPY grafana/backend /opt/msmonitor-visualization/backend
COPY grafana/provisioning /opt/msmonitor-visualization/provisioning
COPY grafana/dashboards /etc/grafana/dashboards
COPY grafana/plugins /opt/msmonitor-visualization/plugins

RUN /usr/share/grafana/bin/grafana --version
ENV MSMONITOR_VISUALIZATION=1
EXPOSE 3000
