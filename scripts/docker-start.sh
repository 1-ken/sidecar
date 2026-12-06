#!/bin/sh
set -e

case "${SIDECAR_ROLE:-api}" in
  api)
    if [ "${RUN_MIGRATIONS:-true}" = "true" ]; then
      alembic upgrade head
    fi
    exec uvicorn app.main:app \
      --host 0.0.0.0 \
      --port "${PORT:-8000}" \
      --proxy-headers \
      --forwarded-allow-ips "${FORWARDED_ALLOW_IPS:-*}"
    ;;
  worker)
    exec python -m app.worker.main
    ;;
  *)
    if [ "$#" -gt 0 ]; then
      exec "$@"
    fi
    echo "Unknown SIDECAR_ROLE: ${SIDECAR_ROLE}" >&2
    exit 1
    ;;
esac
