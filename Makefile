.PHONY: check-env config docker-up docker-down env health migrate test test-host test-integration
.PHONY: lint lint-host smoke plan verify-host
.PHONY: ui-contract ui-test ui-build
.PHONY: release-classify release-test

export PYTHONDONTWRITEBYTECODE := 1

check-env:
	PYTHONPATH=backend/src:backend python backend/scripts/check_local_env.py

env:
	@test -f .env || cp .env.example .env
	@chmod 600 .env
	@echo ".env is ready; add secrets locally and never commit it."

config:
	cd backend && PYTHONPATH=src python -m swing_trading_assistant.config

docker-up:
	docker compose up --build -d

docker-down:
	docker compose down

health:
	curl --fail --silent http://127.0.0.1:8000/health/ready

migrate:
	docker compose run --rm migrate

test:
	docker compose run --rm test

test-host:
	cd backend && PYTHONPATH=src python -m pytest -q -p no:cacheprovider

test-integration:
	docker compose run --rm --build integration-test

lint:
	docker compose run --rm lint

lint-host:
	cd backend && PYTHONPATH=src python -m ruff check . --no-cache
	cd backend && PYTHONPATH=src python -m mypy src --cache-dir=/dev/null

verify-host: test-host lint-host
	cd backend && PYTHONPATH=src python -c 'from pathlib import Path; [compile(p.read_bytes(), str(p), "exec") for root in ("src", "tests") for p in Path(root).rglob("*.py")]'
	cd backend && PYTHONPATH=src python -m alembic upgrade head --sql >/dev/null
	git diff --check

smoke:
	docker compose run --rm worker python scripts/provider_smoke.py

plan:
	docker compose run --rm worker python scripts/run_champion_v1.py

ui-contract:
	docker compose run --rm --no-deps -T test python scripts/export_ui_contract.py > frontend/src/shared/api/openapi.json
	npm --prefix frontend run api:generate

ui-test:
	npm --prefix frontend test

ui-build:
	npm --prefix frontend run build

BASE ?= HEAD~1
release-classify:
	python3 tools/release/classify_change.py $(BASE) HEAD

release-test:
	@if python3 -c 'import pytest' 2>/dev/null; then python3 -m pytest tools/release/tests -q -p no:cacheprovider; \
	else python3 -m unittest discover -s tools/release/tests; fi
