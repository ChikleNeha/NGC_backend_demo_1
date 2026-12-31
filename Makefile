.PHONY: install lint format typecheck test live up down logs migrate seed seed_eval hotspots

install:
	uv sync

lint:
	uv run ruff check .
	uv run ruff format --check .

format:
	uv run ruff format .

typecheck:
	uv run mypy

test:
	uv run pytest

live:
	uv run pytest -m live_llm -q

up:
	docker compose up --build -d

down:
	docker compose down

logs:
	docker compose logs -f api worker

migrate:
	uv run alembic upgrade head

seed:
	uv run python -m app.cli seed

seed_eval:
	uv run python -m app.cli seed-eval

hotspots:
	uv run python -m app.cli hotspots
