.PHONY: check-env config docker-up docker-down env health migrate test lint smoke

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
	PYTHONPATH=src python -m unittest discover -s tests -v

lint:
	PYTHONPATH=src python -m ruff check .
	PYTHONPATH=src python -m mypy

smoke:
	docker compose run --rm worker python scripts/provider_smoke.py
