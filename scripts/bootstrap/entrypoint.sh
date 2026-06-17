#!/bin/sh
set -e

if [ -n "${PROMETHEUS_METRICS_MULTIPROC_DIR:-}" ]; then
    echo "[Entrypoint] Preparing Prometheus multiprocess directory..."
    mkdir -p "${PROMETHEUS_METRICS_MULTIPROC_DIR}"
    rm -f "${PROMETHEUS_METRICS_MULTIPROC_DIR}"/* 2>/dev/null || true
fi

echo "[Entrypoint] Starting Application..."
exec "$@"
