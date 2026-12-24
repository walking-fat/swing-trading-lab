# Swing Trading Assistant

An autonomous paper-trading research system for US stocks and ETFs. It plans trades,
executes them on an [Alpaca](https://alpaca.markets) **Paper** account with broker-side
stops, reconciles every fill, and uses LLMs (Claude and OpenAI models) to analyse results
and propose strategy changes. Those proposals are tested by deterministic replay and
shadow trials before anything is promoted.

It has run continuously on one small cloud host since September 2026. There is no
live-money order path in the code: the broker endpoint is pinned to Paper.

## The rule: adjust and test again

The project runs on one rule. A strategy is changed only on recorded evidence, and every
change goes back through replay, shadow trials and Paper trading before it is trusted.
Nothing is promoted on a good story or a good week.

The benchmark is simply holding QQQ, and no version has beaten it yet. Beating the
benchmark is only the first bar. The goal is a strategy that makes real profit after
costs, so the strategy is still being revised and retested, and the lab keeps running.

## What is in this repository

| Area | What it shows |
| --- | --- |
| Backend | Python 3.12, FastAPI, SQLAlchemy 2, Alembic (53 migrations), PostgreSQL 16. About 95k lines of source in `backend/src`. |
| Tests | More than 4,300 test cases pass in the offline suite (`make test`), with PostgreSQL integration tests on top (`make test-integration`). A [safety scenario catalog](backend/docs/10-paper-safety-scenario-catalog.md) gives every execution defect a permanent ID and a regression test. |
| AI | A provider layer for Anthropic and OpenAI with structured output, a token-budget ledger, a deterministic fallback and a canary provider. Models write analysis and schema-constrained hypotheses; they never have execution authority. |
| Operations | Docker Compose, seven roles from one image, systemd health checks, a dead-man heartbeat, validated backups, a restore drill and a tiered release flow. 74 tagged releases. |
| Process | Built with Claude Code and Codex working in defined roles (coordinator, task workers, a two-model strategy audit). Every commit names its AI co-author. See [CLAUDE.md](CLAUDE.md). |

## How it works

```mermaid
flowchart LR
    data[Market data<br/>Massive, Alpha Vantage, Alpaca] --> planner
    planner[planner<br/>universe and trade plans] --> db[(PostgreSQL<br/>append-only audit)]
    db --> worker[worker<br/>Paper orders, stops,<br/>exits, reconciliation]
    worker <--> broker[Alpaca Paper]
    worker --> db
    db --> advisor[advisor<br/>LLM analysis and<br/>hypotheses]
    advisor --> db
    db --> governor[governor<br/>replay, shadow trials,<br/>promote or roll back]
    governor --> db
    db --> notifier[notifier<br/>email to the owner]
    db --> api[api<br/>read-only health<br/>and review]
```

| Role | Does |
| --- | --- |
| `planner` | Reads market data, builds the daily universe (up to 300 symbols) and publishes trade plans. It never submits orders. |
| `worker` | Executes plans on Alpaca Paper, places protective stops, manages exits and reconciles against the broker. |
| `advisor` | Runs the daily LLM report and the weekly research cycle (at most three hypotheses). |
| `governor` | Runs trials and shadow generations, then promotes, rolls back or freezes a strategy inside a fixed envelope. |
| `notifier` | Emails only what needs the owner's action. |
| `api` | Read-only health and review endpoints. |
| `postgres` | Holds all market, plan, execution, audit and learning evidence. |

Execution rules the code enforces:

- An order intent is committed to the database before any broker call.
- An ambiguous submission is resolved by looking the order up, never by retrying blind.
- Unknown orders or positions, missing stops and incomplete reconciliation stop trading (fail closed).
- Audit rows are never edited.

The full description is in [architecture and operations](docs/architecture-and-operations.md).

## Run it yourself

You need Docker with Compose v2 and Git. Python and PostgreSQL run in containers.

**Without any accounts** (tests and a local stack; no provider is called):

```sh
make test              # backend unit tests in a container
make lint              # Ruff and strict MyPy
make test-integration  # full suite with a disposable PostgreSQL

docker compose build
docker compose up -d postgres
docker compose run --rm migrate
docker compose up -d api worker
make health
```

**With your own accounts** (read-only first):

1. Run `make env` to create a private `.env` from [.env.example](.env.example).
2. Add your own keys: an Alpaca **Paper** key and secret, a Massive market-data key and an
   Alpha Vantage key. Add an OpenAI or Anthropic key if you want the LLM reports.
   The [external account checklist](backend/docs/setup/external-account-checklist.md) lists each one.
3. Set `PROVIDER_CONNECTIVITY_ENABLED=true` and leave `PAPER_ORDER_SUBMISSION_ENABLED=false`.
4. Run `make smoke` to check the providers, then `make plan` to publish plans without sending orders.

Turning on Paper order submission has more preconditions; they are in
[local development](backend/docs/setup/local-development.md). `LIVE_EXECUTION_ENABLED`
stays `false`: nothing in the code can place a live order.

## Repository map

| Path | Owns |
| --- | --- |
| [backend/](backend/README.md) | Application code, strategies, workers, migrations, tests and backend docs |
| [docs/](docs/architecture-and-operations.md) | [Architecture and operations](docs/architecture-and-operations.md). The owner's decision records, work board, review notes and strategy studies also live here; they are private and not in the public copy. |
| [backend/docs/decisions/](backend/docs/decisions/README.md) | Architecture decision records |
| `deploy/` | Host service units (`systemd/`) and the host release guard |
| [tools/release/](tools/release/authority.md) | Tiered release scripts and their standing rules |
| `tools/public/` | The script that produces the public copy of this repository |
| `.claude/skills/` | The role, release and publishing playbooks the AI sessions follow |

Compose files, the Makefile and the ignored `.env` files stay at the repository root.
Backend containers run in `/app/backend`.

## History notes

- A React 19, TypeScript, Vite and Tailwind dashboard existed for the first four weeks
  (`frontend/` in the commit history). It was removed on 2026-09-28 when reporting moved
  to email only.
- The public repository is a copy of a private operating repository, produced by
  [tools/public/export_public.sh](tools/public/export_public.sh). Commits, dates and
  messages are the originals. Two things differ from the private repository:
  - The owner's decision records, work board, review notes and strategy studies are left
    out of every commit. Some links and code comments point to those files; they are
    private on purpose.
  - The host address, SSH key file names, local paths and a few account details are
    replaced with placeholders.
    Commit ids therefore differ from ids quoted in the docs.

## Working on this repository

Roles, sources of truth and close-out rules for AI sessions are in [CLAUDE.md](CLAUDE.md).
Releases follow [.claude/skills/swing-release](.claude/skills/swing-release/SKILL.md) and
[tools/release/authority.md](tools/release/authority.md).

Never commit account data, reports, credentials, environment files or backups. Enable
the push guard in every clone:

```sh
git config core.hooksPath tools/git-hooks
```

## Disclaimer and license

This is personal research software. It is not financial advice, not a promise of profit
and not a substitute for professional advice. Safety controls reduce operational risk;
they do not remove market loss.

Released under the [MIT License](LICENSE).
