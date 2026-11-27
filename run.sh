#!/usr/bin/env bash
set -euo pipefail

SIDECAR_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
NETWORK_NAME="postiz-shared-net"

usage() {
  cat <<EOF
Usage: $(basename "$0") [command]

Commands:
  up          Build and start the sidecar stack in the background (default)
  fg          Build and start the sidecar stack in the foreground
  down        Stop and remove the sidecar containers
  restart     Restart the sidecar stack
  logs [svc]  Follow logs (optionally for a specific service: api, worker, sidecar-db)
  status      Show container status
  help        Show this help message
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
    docker compose -f "$SIDECAR_DIR/docker-compose.yml" --project-directory "$SIDECAR_DIR" up -d --build "$@"
    docker compose -f "$SIDECAR_DIR/docker-compose.yml" --project-directory "$SIDECAR_DIR" ps
    ;;
  fg)
    preflight
    docker compose -f "$SIDECAR_DIR/docker-compose.yml" --project-directory "$SIDECAR_DIR" up --build "$@"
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
