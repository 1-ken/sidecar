#!/usr/bin/env bash
set -euo pipefail

export PATH="$HOME/.local/bin:$PATH"
CMD="${1:-help}"
shift || true

case "$CMD" in
  up)       docker compose up -d --build ;;
  down)     docker compose down ;;
  migrate)  uv run alembic upgrade head ;;
  revision) uv run alembic revision --autogenerate -m "${1:-revision}" ;;
  test)     uv run pytest --cov=app --cov-report=term-missing -v "$@" ;;
  lint)     uv run ruff check app tests && uv run ruff format --check app tests && uv run mypy --strict app tests ;;
  fmt)      uv run ruff format app tests && uv run ruff check --fix app tests ;;
  seed)     uv run python -m app.scripts.seed ;;
  *)
    echo "Usage: ./scripts/manage.sh {up|down|migrate|revision|test|lint|fmt|seed}"
    exit 1
    ;;
esac
