.PHONY: check-env config docker-up docker-down env health migrate test test-host test-integration
.PHONY: lint lint-host smoke plan verify-host
.PHONY: release-classify release-test sync-check lock public-export public-push public-test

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
	docker compose run --rm --build test

test-host:
	cd backend && PYTHONPATH=src python -m pytest -q -p no:cacheprovider

test-integration:
	docker compose run --rm --build integration-test

lint:
	docker compose run --rm --build lint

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

BASE ?= HEAD~1
release-classify:
	python3 tools/release/classify_change.py $(BASE) HEAD

release-test:
	@if python3 -c 'import pytest' 2>/dev/null; then python3 -m pytest tools/release/tests -q -p no:cacheprovider; \
	else python3 -m unittest discover -s tools/release/tests; fi
	python3 -m unittest discover -s deploy/contract-o/recovery-tools -p 'test_*.py'
	# recovery_exposure_check.py imports the backend package, so its test runs in the test image.
	docker compose run --rm --build test python -m unittest discover -s /app/deploy/contract-o -p 'test_*.py'

sync-check:
	python3 tools/release/sync_check.py

# Build the scrubbed public copy next to this checkout (never pushes); see the script header.
public-export:
	tools/public/export_public.sh

# Push the built public copy. Without CONFIRM it only shows what would be pushed.
# CONFIRM is the copy id from the summary the owner approved; see the script header.
public-push:
	tools/public/push_public.sh $(CONFIRM)

# Offline tests for the public-copy tools (needs git-filter-repo and gitleaks for the full run).
public-test:
	python3 -m unittest discover -s tools/public/tests

# Hash-locked backend dependencies (backend/requirements*.lock), resolved in a throwaway
# py3.12 container. Existing pins are kept; only what pyproject.toml changes is re-resolved.
# LOCK_CONSTRAINTS=path/inside/backend pins to e.g. a running image's `pip freeze`.
# The lock diff is reviewed per .claude/skills/swing-release/SKILL.md ("Dependency changes").
UV_VERSION := 0.13.3
# Same digest-pinned base as backend/Dockerfile.
PY_BASE := $(shell sed -n 's/^FROM \([^ ]*\) AS base$$/\1/p' backend/Dockerfile)
LOCK_FLAGS := --universal --python-version 3.12 --generate-hashes --quiet --custom-compile-command "make lock"
lock:
	docker run --rm -v "$(CURDIR)/backend:/w" -w /w $(PY_BASE) sh -ec '\
	  pip install -q --disable-pip-version-check --root-user-action=ignore uv==$(UV_VERSION); \
	  $(if $(LOCK_CONSTRAINTS),grep -v -e "^pip==" -e " @ " $(LOCK_CONSTRAINTS) > /tmp/constraints.txt;) \
	  uv pip compile $(LOCK_FLAGS) $(if $(LOCK_CONSTRAINTS),-c /tmp/constraints.txt) pyproject.toml -o requirements.lock; \
	  uv pip compile $(LOCK_FLAGS) -c requirements.lock --extra dev pyproject.toml -o requirements-dev.lock; \
	  python -c "import tomllib; print(*tomllib.load(open(\"pyproject.toml\", \"rb\"))[\"build-system\"][\"requires\"], sep=chr(10))" \
	    | uv pip compile $(LOCK_FLAGS) - -o requirements-build.lock'
