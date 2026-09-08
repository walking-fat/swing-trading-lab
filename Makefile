.PHONY: check-env config docker-up docker-down env health migrate test test-host test-integration
.PHONY: lint lint-host smoke plan verify-host

export PYTHONDONTWRITEBYTECODE := 1

check-env:
	PYTHONPATH=src:. python scripts/check_local_env.py

env:
	@test -f .env || cp .env.example .env
	@chmod 600 .env
	@echo ".env is ready; add secrets locally and never commit it."

config:
	PYTHONPATH=src python -m swing_trading_assistant.config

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
	PYTHONPATH=src python -m pytest -q -p no:cacheprovider

test-integration:
	docker compose run --rm integration-test

lint:
	docker compose run --rm lint

lint-host:
	PYTHONPATH=src python -m ruff check . --no-cache
	PYTHONPATH=src python -m mypy src --cache-dir=/dev/null

verify-host: test-host lint-host
	PYTHONPATH=src python -c 'from pathlib import Path; [compile(p.read_bytes(), str(p), "exec") for root in ("src", "tests") for p in Path(root).rglob("*.py")]'
	PYTHONPATH=src python -m alembic upgrade head --sql >/dev/null
	git diff --check

smoke:
	docker compose run --rm worker python scripts/provider_smoke.py

plan:
	docker compose run --rm worker python scripts/run_champion_v1.py
