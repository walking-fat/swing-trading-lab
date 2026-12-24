# Swing Trading Assistant

An autonomous paper-trading research system for US stocks and ETFs. It plans trades,
executes them on an [Alpaca](https://alpaca.markets) **Paper** account with broker-side
stops, reconciles every fill, and uses LLMs to analyse its own results and propose
strategy changes. A proposal is adopted only after deterministic tests show it is better.

It has run continuously on one AWS Lightsail host since September 2026. There is no
live-money order path in the code: the broker endpoint is pinned to Paper.

The trading strategy is the experiment. The engineering question behind it is how to let
software and language models change a trading strategy without letting them break
anything or fool themselves.

## At a glance

| | |
| --- | --- |
| **What it does** | Plans long-only swing trades (held up to 15 sessions), executes them on Alpaca Paper, reviews its own results every day and week, and tests strategy changes before adopting them. |
| **Status** | Running since September 2026, 74 tagged releases. It has not beaten simply holding QQQ yet; see [Results so far](#results-so-far). |
| **Language** | Python 3.12 only, with strict MyPy and Ruff. About 95k lines of source and 108k lines of tests. |
| **Backend** | FastAPI, SQLAlchemy 2, Alembic (53 migrations), PostgreSQL 16. |
| **Hosting** | One AWS Lightsail host (Ubuntu 24.04), Docker Compose, systemd timers. |
| **Broker and data APIs** | Alpaca (Paper trading and quotes), Massive (stock market data), Alpha Vantage (earnings calendar). |
| **LLM APIs** | Anthropic Claude and OpenAI GPT, behind one provider layer. |
| **Built with** | Claude Code and OpenAI Codex, directed by one owner. See [How it was built](#how-it-was-built). |

## What to look at

- **Execution that fails closed.** An order intent is committed to the database before
  any broker call, and an unclear submission is resolved by looking the order up, never by
  retrying blind. Every execution defect found so far has a permanent ID and a regression
  test in the [safety scenario catalog](backend/docs/10-paper-safety-scenario-catalog.md).
- **A strategy that changes only on evidence.** LLMs propose; deterministic code decides.
  See [How the strategy improves](#how-the-strategy-improves).
- **LLMs with no authority.** Models write analysis and pick values from a fixed schema.
  They cannot emit code, place orders or promote a strategy. Every call is recorded in a
  token-budget ledger and has a deterministic fallback.
- **Operations for an unattended system.** Health checks every minute, a dead-man
  heartbeat, validated backups, a restore drill and a
  [tiered release flow](tools/release/authority.md).
- **A defined process for AI coding agents.** Several agent sessions work on the
  repository in fixed roles, and two models from different vendors review each strategy
  decision. See [How it was built](#how-it-was-built).

## How the strategy improves

The system reviews its own trading and tries to improve the strategy. Two loops do this.

**The automated loop** runs on the host with no person involved.

```mermaid
flowchart LR
    trades[Paper trades<br/>and fills] --> evidence[Evidence<br/>attribution and<br/>shadow outcomes]
    evidence --> llm[LLM analysis<br/>daily report,<br/>weekly critique]
    llm --> hyp[Hypotheses<br/>at most 3 a week,<br/>fixed schema]
    hyp --> trials[Trials<br/>deterministic replay<br/>and Shadow]
    trials --> gate{Promotion<br/>gate}
    gate -->|pass| promote[Promote<br/>on Paper]
    gate -->|fail| ledger[Reject or defer,<br/>reason recorded]
    promote --> trades
    promote -.->|results degrade| rollback[Roll back<br/>or freeze]
```

1. **Record.** Every plan, order, fill and exit is stored. The system also records what
   happened to the candidates it did *not* trade (shadow outcomes), so it can tell whether
   its selection rule was right.
2. **Analyse.** An LLM writes a daily report and a weekly critique from those facts.
3. **Propose.** Once a week a model may propose up to three hypotheses. A hypothesis
   changes at most three parameters, chosen from a fixed list
   ([strategy/hypothesis.py](backend/src/swing_trading_assistant/strategy/hypothesis.py)).
4. **Test.** The `governor` role tests each hypothesis by deterministic replay and in
   Shadow, where a candidate strategy is evaluated beside the active one and sends no
   orders.
5. **Decide.** A candidate is promoted only if it passes a fixed gate
   ([strategy/paper_autopilot.py](backend/src/swing_trading_assistant/strategy/paper_autopilot.py)):
   at least 250 closed trades, an average result of at least +0.15 R and at least 0.10 R
   better than the current strategy, a profit factor of at least 1.0, a drawdown no more
   than 2 percentage points worse, and a final result not below holding QQQ. A promoted strategy that
   then degrades is rolled back or frozen.
6. **Keep the record.** Every proposal ends as registered, rejected or deferred in an
   append-only ledger, with the reason.

**The review loop** covers what the automated loop is not allowed to change, such as the
strategy's design, position sizing, the gate itself and the test methods. Claude and GPT
each review the evidence independently and work to agreement. Any disagreement that
remains is recorded, and the owner approves the change. Two rules keep this honest. A study is registered before its
results are read, so the question cannot be changed to fit the answer. And a finding
blocks a change only if the reviewer can show how it would alter a result or a decision.
The playbook is [.claude/skills/swing-audit](.claude/skills/swing-audit/SKILL.md).

### Results so far

The benchmark is simply holding QQQ, and no version of the strategy has beaten it yet.
Beating the benchmark is only the first bar: the goal is a strategy that makes real profit
after costs. So the rule is to adjust and test again. Nothing is promoted on a good story
or a good week, and the lab keeps running.

## Architecture

Seven services run from one Docker image (the six below and a one-shot migration job)
and coordinate through PostgreSQL.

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

Compose blanks every key a role does not need. The `advisor` is the only role with LLM
keys, and it has no broker or market-data key.

Execution rules the code enforces:

- An order intent is committed to the database before any broker call.
- An ambiguous submission is resolved by looking the order up, never by retrying blind.
- Unknown orders or positions, missing stops and incomplete reconciliation stop trading (fail closed).
- Audit rows are never edited.

The full description is in [architecture and operations](docs/architecture-and-operations.md).

## Tech stack and services

| Layer | Used |
| --- | --- |
| Language | Python 3.12, checked with Ruff and strict MyPy (`make lint`). |
| Web and data | FastAPI, SQLAlchemy 2, Alembic, PostgreSQL 16, httpx |
| Tests | pytest. More than 4,300 test cases pass in the offline suite (`make test`), with PostgreSQL integration tests on top (`make test-integration`). |
| Packaging | Docker and Docker Compose; all seven roles run from one image. |
| Hosting | One AWS Lightsail host in `us-west-2`, Ubuntu 24.04. systemd timers run the health check, backups and a dividend-data refresh outside Compose. Lightsail snapshots and an AWS status alarm sit outside the host. |
| Releases | A tiered flow (classify, test, review, deploy, five-minute acceptance), run outside US market hours. Each release is tagged `deployed/*`. |

| External service | Used for |
| --- | --- |
| [Alpaca](https://alpaca.markets) | Paper brokerage (orders, stops, positions, fills) and live quotes |
| [Massive](https://massive.com) | Stock market data: price history, universe discovery, dividends |
| [Alpha Vantage](https://www.alphavantage.co) | Earnings calendar |
| Anthropic API (Claude) | Daily report and weekly critique |
| OpenAI API (GPT) | Daily report and weekly critique (the other provider), and strategy hypotheses |
| SMTP (Gmail) | Email to the owner |
| [healthchecks.io](https://healthchecks.io) | Dead-man heartbeat, for when the host cannot send its own alert |

There is no TypeScript in the current code. A React and TypeScript dashboard existed for
the first four weeks and was removed; see [History notes](#history-notes).

## How it was built

One person owns the project: the goals, every strategy and money decision, and every
release approval. The code and documents were written with AI coding agents.

| Who | Role |
| --- | --- |
| **OpenAI Codex (GPT models)** | Started the project and wrote the first four weeks, September 2026: the foundation, the first Paper execution path and the cloud deployment. Since then GPT has been the independent second reviewer in the strategy audits. |
| **Claude Code (Claude Opus and Fable models)** | Main builder and operator since 2026-09-27. Runs the coordinator, task-worker and strategy-audit sessions. |
| **Owner** | Sets direction, makes the decisions, relays the two-model reviews and approves releases. |

How the work is organised:

- **Fixed roles.** One coordinator session owns merges, releases and cleanup. Task workers
  build in their own git worktree and report back. One strategy-audit session runs the
  two-model reviews. The rules are in [CLAUDE.md](CLAUDE.md), which Codex reads through
  [AGENTS.md](AGENTS.md).
- **Playbooks in the repository.** Each role, the release flow and the publishing flow
  have a short skill file under `.claude/skills/`.
- **Attribution in every commit.** Since 2026-09-28 a commit hook requires a
  `Co-Authored-By` line naming the AI model. Earlier commits had no such line. The owner
  attributed them afterwards (nearly all to Codex), and the public copy adds that line to
  each of them.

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
  messages are the originals. Three things differ from the private repository:
  - The owner's decision records, work board, review notes and strategy studies are left
    out of every commit. Some links and code comments point to those files; they are
    private on purpose.
  - The host address, SSH key file names, local paths and a few account details are
    replaced with placeholders.
  - Commits made before the co-author rule get their co-author line added to the message.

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
