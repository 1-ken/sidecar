#!/usr/bin/env bash
set -euo pipefail

SIDECAR_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
NETWORK_NAME="postiz-shared-net"

usage() {
  cat <<EOF
Usage: $(basename "$0") [command]

Commands:
  up              Rebuild images, recreate containers, start in background (default)
  up-logs [svc]   Same as up, then follow logs (default: all; or api / worker / sidecar-db)
  fg              Rebuild images, recreate containers, start in foreground (logs in this terminal)
  down            Stop and remove the sidecar containers
  restart         Rebuild images and force-recreate the sidecar stack
  logs [svc]      Follow logs only (optionally for api, worker, sidecar-db)
  status          Show container status
  help            Show this help message

Build: up / up-logs / fg / restart always pass --build --force-recreate (no stale images).
EOF
}

preflight() {
  if ! command -v docker >/dev/null 2>&1; then
    echo "Error: docker is not installed or not in PATH." >&2
    exit 1
  fi

  if [ ! -f "$SIDECAR_DIR/.env" ]; then
    echo "Error: $SIDECAR_DIR/.env not found. Copy .env.example to .env and configure it first." >&2
    exit 1
  fi

  if ! docker network inspect "$NETWORK_NAME" >/dev/null 2>&1; then
    echo "Creating external Docker network '$NETWORK_NAME'..."
    docker network create "$NETWORK_NAME" >/dev/null
  fi
}

CMD="${1:-up}"
shift || true

case "$CMD" in
  up)
    preflight
    docker compose -f "$SIDECAR_DIR/docker-compose.yml" --project-directory "$SIDECAR_DIR" up -d --build --force-recreate "$@"
    docker compose -f "$SIDECAR_DIR/docker-compose.yml" --project-directory "$SIDECAR_DIR" ps
    ;;
  up-logs)
    preflight
    docker compose -f "$SIDECAR_DIR/docker-compose.yml" --project-directory "$SIDECAR_DIR" up -d --build --force-recreate
    docker compose -f "$SIDECAR_DIR/docker-compose.yml" --project-directory "$SIDECAR_DIR" ps
    docker compose -f "$SIDECAR_DIR/docker-compose.yml" --project-directory "$SIDECAR_DIR" logs -f "$@"
    ;;
  fg)
    preflight
    docker compose -f "$SIDECAR_DIR/docker-compose.yml" --project-directory "$SIDECAR_DIR" up --build --force-recreate "$@"
    ;;
  down)
    docker compose -f "$SIDECAR_DIR/docker-compose.yml" --project-directory "$SIDECAR_DIR" down "$@"
    ;;
  restart)
    preflight
    docker compose -f "$SIDECAR_DIR/docker-compose.yml" --project-directory "$SIDECAR_DIR" up -d --build --force-recreate "$@"
    ;;
  logs)
    docker compose -f "$SIDECAR_DIR/docker-compose.yml" --project-directory "$SIDECAR_DIR" logs -f "$@"
    ;;
  status)
    docker compose -f "$SIDECAR_DIR/docker-compose.yml" --project-directory "$SIDECAR_DIR" ps "$@"
    ;;
  help|-h|--help)
    usage
    ;;
  *)
    echo "Unknown command: $CMD" >&2
    usage
    exit 1
    ;;
esac
