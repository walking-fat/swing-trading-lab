# Local Development Setup

Commands below run from the repository root. Backend source, tests, config and
Python tools now live under `backend/`; container commands run in `/app/backend`.
The root `.env` files, Compose files, deployed backups and state paths stay in place.


## Prerequisites

- Current Docker Desktop with Docker Compose v2
- Git
- Password-manager entries for provider credentials

Compose must support the long `env_file` syntax with `required: false`. Python
and PostgreSQL run in containers; host Python is optional.

## Worktrees and secrets

An ignored `.env` belongs to one checkout and is not copied into Git worktrees.
Provider checks require a separate mode-600 `.env` in the active worktree.
Never print, commit, symlink, or copy secret values through chat or logs.

For offline work, `.env` may be absent. If present, keep it mode 600. Local
Compose defaults leave provider connectivity, Paper submission, and Live
execution disabled.

## Safe local start

```text
docker compose build
docker compose up -d postgres
docker compose run --rm migrate
docker compose up -d api worker
make health
```

Readiness is HTTP 503 until PostgreSQL reaches the exact Alembic head, then 200.
Run the offline release checks with:

```text
make test
make lint
```

`make verify-host` is the Docker-independent release gate when Python 3.12 and
development dependencies are installed. It runs the complete regression suite,
Ruff, strict MyPy, in-memory compilation, offline Alembic SQL generation, and
`git diff --check`. Host Make targets disable persistent test/type/lint/bytecode
caches. Prefer Docker's disposable check containers; if host Python is needed,
reuse one ignored `.venv` per checkout rather than dated environments in `/tmp`.
Remove task-specific temporary scripts, exports and staging archives after their
verified use. Durable evidence belongs in tests, concise docs or the database,
not in temporary files.

## Read-only provider verification

For an explicitly authorized read-only smoke test, configure Massive and Alpaca
Paper credentials, set only:

```text
PROVIDER_CONNECTIVITY_ENABLED=true
PAPER_ORDER_SUBMISSION_ENABLED=false
LIVE_EXECUTION_ENABLED=false
```

Then run `make smoke`. It reads recent SPY bars, an Alpaca SPY activation
snapshot, and Paper account/clock/calendar facts. It emits only sanitized
fields, does not call OpenAI, and cannot submit orders.

## Plan-only run

With connectivity enabled and both execution flags false, `make plan` reads the
exchange calendar and Massive bars, stores normalized lineage, evaluates the
current daily universe, ranks candidates, and publishes immutable
`PUBLISHED_NO_SUBMISSION` Paper plans. It never creates a broker request.

The current production policy evaluates up to 100 symbols and permits at most 15
concurrent active or pending Paper positions. Exact scope and risk limits live in
ADR 0022 and the [trading and risk policy](../02-trading-and-risk-policy.md); do not duplicate mutable production
status here.

## Staged Paper activation

Before any local order-bearing Paper check, confirm the database is at the
repository's current migration head and that a fresh complete broker checkpoint
exists. Required authority settings are:

```text
APP_ENV=paper
PROVIDER_CONNECTIVITY_ENABLED=true
PAPER_ORDER_SUBMISSION_ENABLED=true
LIVE_EXECUTION_ENABLED=false
ALPACA_TRADING_BASE_URL=https://paper-api.alpaca.markets
```

The deployment and broker adapter enforce separate submission arms. Plan claims
also require exact activation evidence, fresh complete reconciliation, broker /
journal agreement, sufficient settled cash and non-marginable buying power, an
active unblocked USD Paper account, and closed circuit breakers. Intent and
dispatch facts are durable before broker mutation; ambiguous submission is
lookup-only on recovery and is never blindly retried.

Common-stock entry and mandatory exit checks use Alpha Vantage's complete
three-month earnings CSV, cached for 12 hours. Configure
`ALPHA_VANTAGE_API_KEY` with `scripts/configure_alpha_vantage.py`; never place
the key in argv, Git, or logs. Missing, unauthorized, malformed, or stale event
evidence fails closed. Verified ETFs skip the company calendar but retain every
other provider, reconciliation, risk, and execution gate.

Production status lives in `docs/architecture-and-operations.md` and release
history in `docs/upgrade/HISTORY.md` (repository root); this runbook intentionally
contains no dated test transcript.
