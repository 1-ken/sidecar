.PHONY: up down migrate revision test lint fmt seed

UV ?= uv

up:
	docker compose up -d --build

down:
	docker compose down

migrate:
	$(UV) run alembic upgrade head

revision:
	$(UV) run alembic revision --autogenerate -m "$(m)"

test:
	$(UV) run pytest --cov=app --cov-report=term-missing -v

lint:
	$(UV) run ruff check app tests
	$(UV) run ruff format --check app tests
	$(UV) run mypy --strict app tests

fmt:
	$(UV) run ruff format app tests
	$(UV) run ruff check --fix app tests

seed:
	$(UV) run python -m app.scripts.seed
