.PHONY: check lint type test db fmt hooks

check: lint type test   ## everything CI runs for Python

lint:
	uv run ruff check .
	uv run ruff format --check .
	uv run lint-imports

fmt:
	uv run ruff check --fix .
	uv run ruff format .

type:
	uv run mypy .

test:
	uv run pytest

db:   ## local Postgres 16 on :5432
	docker compose up -d --wait db

hooks:   ## enable the repo's commit-msg hook
	git config core.hooksPath .githooks
