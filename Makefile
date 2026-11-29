.PHONY: schema check lint type test db fmt hooks promote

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

promote:   ## fast-forward main to the last staging deploy and deploy prod
	.github/workflows/scripts/promote.sh

schema:   ## regenerate openapi.yaml (a test fails when it is stale)
	SERVICE_ROLE=api uv run python manage.py spectacular --file openapi.yaml --validate --fail-on-warn
