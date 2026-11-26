#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SIDECAR_DIR="${SIDECAR_DIR:-$(cd "$SCRIPT_DIR/.." && pwd)}"
WORKSPACE_ROOT="$(cd "$SIDECAR_DIR/.." && pwd)"
POSTIZ_DIR="${POSTIZ_DIR:-$WORKSPACE_ROOT/postiz-app}"
NETWORK_NAME="postiz-shared-net"

ensure_network() {
  docker network inspect "$NETWORK_NAME" >/dev/null 2>&1 || docker network create "$NETWORK_NAME"
}

CMD="${1:-help}"
case "$CMD" in
  network)
    ensure_network
    echo "Network '$NETWORK_NAME' is ready."
    ;;
  up)
    ensure_network
    echo "Starting Postiz Docker stack ($POSTIZ_DIR)..."
    docker compose -f "$POSTIZ_DIR/docker-compose.yaml" -f "$POSTIZ_DIR/docker-compose.override.yml" up -d
    echo "Starting Sidecar stack ($SIDECAR_DIR)..."
    docker compose -f "$SIDECAR_DIR/docker-compose.yml" up -d --build
    ;;
  down)
    echo "Stopping Sidecar stack..."
    docker compose -f "$SIDECAR_DIR/docker-compose.yml" down
    echo "Stopping Postiz stack..."
    docker compose -f "$POSTIZ_DIR/docker-compose.yaml" -f "$POSTIZ_DIR/docker-compose.override.yml" down
    ;;
  status)
    echo "=== Postiz ($POSTIZ_DIR) ==="
    docker compose -f "$POSTIZ_DIR/docker-compose.yaml" -f "$POSTIZ_DIR/docker-compose.override.yml" ps
    echo "=== Sidecar ($SIDECAR_DIR) ==="
    docker compose -f "$SIDECAR_DIR/docker-compose.yml" ps
    echo "=== Sidecar Health ==="
    curl -fsS http://127.0.0.1:8000/api/v1/health || true
    echo ""
    curl -fsS http://127.0.0.1:8000/api/v1/ready || true
    echo ""
    ;;
  *)
    echo "Usage: $0 {network|up|down|status}"
    exit 1
    ;;
esac
