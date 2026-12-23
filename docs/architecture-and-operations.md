# Architecture and operations (current)

How the system runs today. Purpose, accounts and email policy: [owner-decisions](owner-decisions.md). Open work: [handoff board](handoff/README.md). Release history: [upgrade/HISTORY.md](upgrade/HISTORY.md). Standing rules: [tools/release/authority.md](../tools/release/authority.md). Host runbook details: [cloud operations](../backend/docs/setup/cloud-operations.md).

## What it does
The system runs an autonomous Alpaca **Paper** lab and emails the owner only what needs action. The pipeline is: discovery and a daily universe of up to 100 symbols (up to 300 from the W-34 effective session: `paper_universe.WIDE_UNIVERSE_EFFECTIVE_SESSION`, see docs/reviews/2026-12-w34-wide-universe.md), then Champion planning, Paper execution with broker GTC stops, fills and exits, structured attribution, AI hypotheses, deterministic replay/Shadow trials, and finally gated Paper promotion, rollback or freeze. The owner gets qualified BUY suggestions and exit advice for the real account and executes them by hand. There is no Live order path in code; Alpaca is pinned to the Paper endpoint. There is no UI (removed 2026-09-28; the old UI branch is in the local archive bundle, see "Remote and backup").

Strategy research status: T9 concluded "hold QQQ" (see owner-decisions). The Paper sleeve is a data lab, not a proven edge.

## Runtime
There is one Lightsail Ubuntu 24.04 host (`us-west-2`), and the app lives in `/opt/swing-trading-assistant`. It runs as Compose project `swing-trading-assistant` with `compose.yaml` + `compose.cloud-paper.yaml`. All roles run from one image built from `backend/Dockerfile`.

| Role | Does | Cadence | Credentials |
|---|---|---|---|
| `postgres` 16 | All market, plan, execution, audit, learning and notification evidence (append-only for audit) | — | loopback only, named volume |
| `migrate` | `alembic upgrade head`, one-shot | per release | DB |
| `api` | Read-only health and review endpoints (`/health/*`, `/advisor/latest`, `/review/*`) on 127.0.0.1:8000 | — | DB only |
| `planner` | Market data, discovery/universe, Champion plans, history/benchmark backfill (out of hours); no submission | 30 s poll | market data |
| `worker` | Alpaca Paper execution, exits, protection, reconciliation; orders only on quote age ≤ 5 s | 30 s poll | Alpaca Paper |
| `advisor` | LLM analysis (provider per `LLM_PROVIDER`, see below), weekly research cycle (≤ 3 hypotheses) | 5 min poll | LLM provider keys only |
| `governor` | Trials, Shadow, Paper autopilot promotion/rollback/freeze | 15 min poll | DB only |
| `notifier` | Sends IMMEDIATE outbox mail (strategy change, owner BUY/withdraw/exit advice, safety, monthly scorecard on the first trading day 08:00 PT) | 5 min poll | SMTP (`.env.notification`, mode 600) |

Memory limits (W-35, `compose.cloud-paper.yaml`, `mem_limit`): planner 512 MiB, worker 384 MiB, advisor 384 MiB, governor 768 MiB; api, notifier and postgres unlimited; no CPU limits. A role over its limit is OOM-killed and restarted by `restart: unless-stopped`; `docker inspect` shows `OOMKilled`/`RestartCount`. Exit supervision reads Alpaca positions and the broker clock once per worker cycle and shares them across open plans (re-read when older than 2 s at the point of use or after an exit command); the shared read's start opens each plan's 5-second collection window. Above 12 open positions the advisor prompt keeps full detail only for positions needing attention and one line for the rest, stated in `prompt_compaction.position_compaction`.

Host config for running costs (W-01f): `RUNNING_COST_USD_MONTHLY` (fixed hosting plus data cost, decimal USD per month), `RUNNING_COST_AS_OF` (ISO date that figure was set; set both or neither) and `MODEL_PRICE_TABLE_JSON` (model name to `input_usd_per_million`, `output_usd_per_million`, `as_of`, optionally `cache_read_usd_per_million` and `cache_write_usd_per_million`) live in `.env.notification` on the host, never in git. The notifier reads them into the scorecard's `costs` data block (total, fixed, token, per-account incremental). They are not mailed and not netted out of returns. Unset values or an unpriced model read UNKNOWN, never 0. A malformed value fails the notifier's config check at startup.

### LLM providers
The advisor's daily report and the weekly critique go through `backend/src/swing_trading_assistant/llm/` (W-16): `OpenAIClient` (Responses API, the pre-W-16 request body), `AnthropicClient` (`anthropic` SDK, structured output, adaptive thinking, `fallbacks=default`, no prompt-cache breakpoint because one run a day never reads a cache entry; cache token fields and cache prices stay in the ledger) and `DeterministicFallback` (no call; the existing deterministic report). The hypothesis loop is unchanged and OpenAI-only. Host settings (advisor `.env`; all optional):
- `LLM_PROVIDER` = `openai` (default) or `anthropic`. `OPENAI_RESEARCH_ENABLED` stays the one model-call gate for every provider.
- `ADVISOR_MODEL`, `ADVISOR_EFFORT`, `CRITIQUE_MODEL`, `CRITIQUE_EFFORT`, `ADVISOR_MAX_OUTPUT_TOKENS`, `CRITIQUE_MAX_OUTPUT_TOKENS`. Unset means the provider default (Anthropic: advisor `claude-opus-5-5` medium, critique `claude-fable-5-2` high; critique-model output cap 16000, max 16000; OpenAI: critique = advisor model and output cap). With `openai`, `OPENAI_ADVISOR_MODEL`, `OPENAI_ADVISOR_REASONING_EFFORT`/`OPENAI_REASONING_EFFORT` and `OPENAI_ADVISOR_MAX_OUTPUT_TOKENS` stay aliases for one release; with `anthropic` (primary or canary) every `OPENAI_*` alias is ignored and the output ceiling is `ADVISOR_MAX_OUTPUT_TOKENS` or 8000.
- `ADVISOR_MAX_INPUT_TOKENS`, `CRITIQUE_MAX_INPUT_TOKENS`: preflight input caps in the provider's own token count, default 16k/10k on OpenAI (unchanged; `OPENAI_STRATEGY_MAX_INPUT_TOKENS` is the advisor alias) and 80k/64k on Anthropic (advisor default named `ADVISOR_DEFAULT_MAX_INPUT_TOKENS` in `config.py`; 32k to 80k by W-44, owner 2026-12-12), at most 80k (advisor) / 64k (critique). The Friday daily report on the critique model uses the advisor cap. Over the cap the run stores the deterministic fallback (`INPUT_BUDGET_EXCEEDED`). The canary uses its provider's defaults.
- Weekly session (owner, 2026-11-16): when the critique model differs from the advisor model, the daily report runs on the critique model (Mon–Thu prompt and schema, advisor input cap, critique output cap, reservation purpose `weekly-daily`); any failure falls back to the advisor-model daily report (its own keys), whose deterministic fallback is unchanged. The weekly critique is then a separate call (purpose `weekly-critique`) that fills only `weekly_critique`; any critique failure stores an INCONCLUSIVE critique with a `CRITIQUE_*` or budget reason and the generations the usage ledger shows as spent, and never replaces the daily report. Usage lands in `llm_usage.weekly_critique` and `llm_usage.friday_model_attempt`. Each key gets at most one paid generation; a retry reuses the session's frozen input snapshot (`ADVISOR_INPUT_SNAPSHOT_FROZEN`), so its count matches and the ledger refuses it with a named reason (`MODEL_ATTEMPT_ALREADY_RESERVED`; a changed prompt is `COUNT_REQUEST_CHANGED`).
- Built-in prices fill gaps in `MODEL_PRICE_TABLE_JSON` (a table entry wins; no table still means UNKNOWN): `claude-fable-5-1` $10/$50, `claude-fable-5-2` $8/$40 per M.
- `LLM_REQUEST_TIMEOUT_SECONDS` (default 180, max 600): per-call Anthropic timeout, raised only when the output ceiling needs more at 60 tokens/s. The SDK makes no retries, so one ledgered attempt is one request; a timeout is a retryable failure and, under the ledger, becomes the deterministic fallback for that session, as on OpenAI.
- `ANTHROPIC_API_KEY`: required when the gate is on and Anthropic is the provider or the canary. Compose blanks it for every role except the advisor.
- `LLM_CANARY_PROVIDER` (empty = off) and `LLM_CANARY_{ADVISOR,CRITIQUE}_{MODEL,EFFORT}`: after the primary report is stored, the canary provider runs on the same facts. Its report goes to `audit_events` (`ADVISOR_CANARY_REPORT`; failures `ADVISOR_CANARY_FAILED`), never to `advisor_reports`, so it is never mailed or used downstream. A canary failure only sets `canary_status` in the cycle log line. An invalid canary value (provider, model, effort, or its missing key) never stops the advisor: the canary is switched off with a `CANARY_DISABLED` warning naming the setting, and the primary loads as usual. Primary settings stay strict. The canary uses its own reservation purpose (`advisor-canary`) under the same global cap of three generation attempts per UTC day (a Friday may spend the critique-model daily, its advisor fallback and the critique, so a canary is refused then).
- Every reservation and finished row in the generation ledger carries `provider` and, for Anthropic, cache read/creation tokens and `served_model` when a server-side refusal fallback answered on another model; the scorecard prices by the served model, so that model needs a price row too. Stored advisor reports carry `provider`, `model` and `llm_usage`.
- `/health/ready` `providers` shows `llm_provider`, `llm_advisor` / `llm_critique` (`provider:model:effort`), the canary provider and routes, and whether each key is configured (never the key).
- Compare the two providers with `python -m scripts.compare_llm_reports --since YYYY-MM-DD --psql-command ...` from `backend/` (read-only).

Strategy and risk: [Champion strategy](../backend/docs/07-champion-v1-strategy.md) and [trading and risk policy](../backend/docs/02-trading-and-risk-policy.md). The key points:
- Sizing is `champion-paper-research-15-v2` for new plans.
- The exit policy is bound per plan at publish time: `fixed-10-v1` for legacy plans, `conditional-hold-v1` for new ones.
- The autopilot envelope is in `strategy/paper_autopilot.py` (`paper-auto-promotion-v2`: docs/19 §6 bar — ≥ 250 trades, avg R ≥ +0.15 and ≥ base + 0.10, PF ≥ 1.0, DD ≤ base + 2 pp, not below holding QQQ; replay promotion also needs a clean-universe gate record, which nothing produces yet, so only Shadow evidence can promote).
- The hypothesis space (`strategy/hypothesis.py`) includes the design-only exits `trailing-dead-money-v1`/`-v2`; they are never activatable until an exit-engine runner exists.
- Every research proposal gets a row in the append-only `research_dispositions` ledger (A-05/N-05; `persistence/research_dispositions.py`): a trial verdict records REJECTED (reason codes) or DEFERRED ("awaiting Shadow evidence"); a weekly critique's `next_experiment` records DEFERRED ("awaiting model review"); review models and the coordinator append REGISTERED/REJECTED/DEFERRED with `backend/scripts/record_disposition.py` (`--list-open` shows hypotheses past the 7-day due window). The scorecard facts carry counts and the past-due list; the owner mail does not.

Execution invariants:
- Intents commit before any broker call.
- Ambiguous dispatch is resolved by lookup, never by blind retry.
- Unknown orders or positions, missing protection and incomplete reconciliation fail closed.
- Audit rows are never edited.

The permanent regression list is the [safety scenario catalog](../backend/docs/10-paper-safety-scenario-catalog.md).

## Health, alerts, backups
- **`swing-healthcheck.timer`** runs every minute as root, outside Compose, via `python3 -m scripts.cloud_health_alert`.
  - `cloud_healthcheck.classify` decides critical vs degraded. Critical covers:
    - role liveness (heartbeat windows 10/20/10/15/30 min for worker/planner/notifier/advisor/governor)
    - postgres
    - API readiness
    - unprotected position
    - reconciliation mismatch over 10 min
    - provider or SMTP auth failure
    - required exit blocked, or exit data missing, for over 15 min in regular session (T12)
  - Stale market data alone is not an incident; the worker skips the cycle and counts it.
  - A critical incident needs 3 consecutive checks, then sends one `[Swing] UNHEALTHY — <cause>` mail. There is no repeat, no degraded mail and no recovery mail.
  - One degraded exception (owner decision 2026-11-30): a `cycle:<role>` incident (governor, planner, advisor or notifier failing every cycle) open 4 h sends the same mail once. Other degraded causes stay digest-only. It does not make the host unhealthy or pause the dead-man heartbeat.
  - State lives in `/var/lib/swing-trading-assistant/` (`health-alert-state.json`, `health-incidents.jsonl`). Never reset it.
- **Dead-man heartbeat:** the alert script pings healthchecks.io hourly (`DEADMAN_PING_URL` in `.env.notification`; 1 h period, 2 h grace). This covers the case where the host cannot send its own mail.
- **`swing-backup.timer`** runs 08:30 UTC daily (`backend/scripts/cloud_backup.py`). It writes a validated `pg_dump` and keeps 8 days.
  - The list check does not prove a restore works; see the drill below.
  - Release backups go to `/opt/swing-trading-assistant/backups/<release>/`. The 3 newest `/opt/swing-trading-assistant.rollback-*` dirs are kept.
  - Unused images and build cache older than 14 days are pruned after quiet releases.
- **`swing-dividends.timer`** runs 11:00 UTC on days 25–31 and 1–7 (before the first-trading-day 08:00 PT scorecard slot; `backend/scripts/cloud_dividends.py`): benchmark dividends `refresh --through auto` then `validate` in the worker container, one JSON report per run in `/opt/swing-trading-assistant/backups/dividends/` (newest 90 kept). Refresh stores each symbol that passes (`stored` / `not_stored` in the report; the scorecard reads coverage per symbol) and lists recent Massive ex-dates that Yahoo does not show yet as `unconfirmed_recent` (`backend/scripts/benchmark_dividends.py` docstring); any failing symbol still fails the run. A failed run exits non-zero and a failed or >21-day-old newest run is the degraded `benchmark_dividends_stale` warning (digest only, no mail).
- **Outer layer:** Lightsail snapshots and the AWS `StatusCheckFailed` alarm.
- **Read-only diagnosis** on the host: `python3 -B backend/scripts/operations_snapshot.py` and `python3 -B backend/scripts/cloud_healthcheck.py`. Do not run `cloud_health_alert.py` for diagnosis, because it sends mail and changes state.
  - From the Mac: `python3 tools/release/capture_baseline.py --cache`.
  - Compare the last due eligible session with durable completion. Weekends, holidays, no signal and insufficient samples are not a dead scheduler.

## Exchange closures (Shadow generation, docs/24 P12)
An unscheduled full-exchange closure inside a frozen Shadow generation is exempted only when it is recorded with `backend/scripts/record_exchange_closure.py` (W-05c; rules and refusal codes in [the W-05b note](reviews/2026-10-w05b-closure-amendment.md)).
- **Who and when:** the coordinator, as soon as the exchange announces the closure and before the planning cut of the session before it. A later record leaves that session's planning failed closed (drift) and its read INCOMPLETE. Nothing is accepted after the terminal read cutoff, and at most five closures per generation.
- **How:** on the host, from `/opt/swing-trading-assistant`, in a one-off worker container (the worker's Alpaca credentials, the production DB). Pass only the date and the notice: an HTTPS URL, or a saved file plus `--notice-source <url>`. The notice text must contain the date as `YYYY-MM-DD`, `Month D, YYYY` or `D Month YYYY`. The tool reads the Alpaca calendar itself and takes every time from the DB clock. Rehearse with `--dry-run`, which fetches, checks and inserts, then rolls back and prints the would-be ordinal. Then run it again without the flag. `status --generation latest` lists the recorded closures and how many remain.
  ```sh
  docker compose -f compose.yaml -f compose.cloud-paper.yaml run --rm --no-deps \
    -v /opt/swing-trading-assistant/backups/closures:/app/backups/closures worker \
    python -m scripts.record_exchange_closure record --generation latest \
    --date YYYY-MM-DD --notice https://... --dry-run
  ```
- **Guard:** without `--dry-run` the tool refuses to run from a `.claude/worktrees/` checkout. It also refuses unless `SWING_ENVIRONMENT=production` is set (in the host `.env` only, never committed) and `DATABASE_URL` is the production Compose `postgres` URL.
- **Archive:** each record writes `backups/closures/<generation_id>/<date>/` with `calendar.json`, `notice.<ext>` and `evidence.json` (the row as stored). A dry run writes the same files under `<date>/dry-run/`. The host directory must be writable by the container's `app` user. Both bodies are also stored byte for byte in `paper_shadow_generation_closures`.
- **A refusal** prints a JSON report with its reason code, exits 1, stores nothing and writes no archive. Fix the cause and run again: find a notice that names the date, or wait until the provider calendar drops the session. Never record a different notice for an already recorded date (`CONFLICT`). A date that is never recorded stays unexempted, and the reads that include it are INCOMPLETE.
- A dry run on a fixture generation is part of the launch release.

## Release flow
The steps (classify T0/T1/T2, test, baseline, freeze, review, gate, stage, deploy affected roles outside US market hours, 5-minute acceptance, tag and push) are in [.claude/skills/swing-release/SKILL.md](../.claude/skills/swing-release/SKILL.md); the rules are in [authority](../tools/release/authority.md).

Host release guard and baseline collector: `deploy/contract-o/recovery-tools/`.

## Remote and backup
- Remote `origin` = `github.com/walking-fat/swing-trading-assistant`, **private**: owner is the only collaborator, no deploy keys, no Actions secrets. GitHub secret scanning is not available on this plan, so the local pre-push guard below is the check. `gh` authenticates over HTTPS.
- One branch: `main`. What runs on the host is the newest `deployed/*` tag (the `production` branch was dropped 2026-09-29; add a `dev` branch only if live-account work needs a pre-merge stage). Session work happens on local `claude/*` branches and merges into `main`.
- Pushed: `main`, tags `deployed/*`, and `refs/notes/commits` (Codex attribution for old commits; GitHub does not display notes, `git log --notes` does). Session branches (`claude/*`) stay local.
- Hooks in `tools/git-hooks/`: `pre-push` (secret guard, below) and `commit-msg` (co-author trailer required, see owner-decisions "Working style").
- Never pushed: `.env*` (except `.env.example` with empty values), `backups/`, DB dumps, `.release/`, `*.pem`/keys, `.claude/settings.local.json`, account data or receipts that contain it. No force-push or history rewrite without the owner. History is kept as committed (no squashing): `deployed/*` tags and host revision markers point at these SHAs.
- Guard: `tools/git-hooks/pre-push` refuses forbidden paths and high-confidence key/token patterns in any commit not yet on the remote. Enable it in every clone: `git config core.hooksPath tools/git-hooks`.
- Keep in sync: push `main` after every merge; after a deploy, push the new `deployed/*` tag (swing-release skill, "Sync the remote"). Check: `git rev-parse "$(git tag -l 'deployed/*' --sort=-creatordate | head -1)^{commit}"` equals the `release` marker from `capture_baseline.py --cache`, and `git ls-remote origin 'refs/tags/deployed/*'` lists that tag.
- Unmerged old work (the 9 former `archive/*` tags, 28 commits: Codex branches, UI dashboard, notifier-prefix docs) was removed from GitHub and the local repo on 2026-09-29. It is kept only in `backups/archive-tags-2026-09-29.bundle` in the main checkout (gitignored, never pushed). Restore: `git fetch backups/archive-tags-2026-09-29.bundle 'refs/tags/*:refs/tags/*'`.
- The server IP, SSH key filename and the Mac-local author email are in history; accepted by the owner for a private repo (2026-09-29).
- Public copy (owner, 2026-12-23): a scrubbed copy of `main` is published as a separate public repository; `origin` stays private and its history is never rewritten. When and how: [.claude/skills/swing-public/SKILL.md](../.claude/skills/swing-public/SKILL.md). What is removed or replaced: `tools/public/rules/` (private records such as owner decisions, the board, review notes and strategy studies are removed from every commit; the values above are replaced). The public copy has its own commit ids and only `main` plus the `deployed/*` tags.

## Restore drill (local, isolated)
Take one completed host backup. Copy it read-only to a mode-700 local directory, verify its SHA256 against the host, and record the PostgreSQL image. Then restore it into a scratch container with **no network, no ports, no production credentials or volumes**:

```sh
docker run -d --name swing-restore-UNIQUE --network none --memory 768m --cpus 1 \
  --mount type=tmpfs,destination=/var/lib/postgresql/data,tmpfs-size=2147483648 \
  -e POSTGRES_HOST_AUTH_METHOD=trust -e POSTGRES_USER=swing -e POSTGRES_DB=swing \
  sha256:RECORDED_LOCAL_PG16_IMAGE_ID
docker exec swing-restore-UNIQUE pg_isready -U swing -d swing
docker exec -i swing-restore-UNIQUE pg_restore -U swing -d swing \
  --no-owner --no-privileges --exit-on-error < /PRIVATE/LOCAL/BACKUP.dump
docker exec swing-restore-UNIQUE psql -X -U swing -d swing -At -v ON_ERROR_STOP=1 \
  -c 'BEGIN READ ONLY; SELECT version_num FROM alembic_version; SELECT count(*) FROM paper_fill_observations; COMMIT;'
```

Record the exit code, duration, schema and counts, then remove only that container. Never start worker, governor, advisor or notifier on restored data.

The last successful drill was 2026-09-27, on the 2026-09-26 dump. Repeat it after schema or backup-format changes and before a high-risk migration. A dump restore does not verify snapshot recovery, credentials, mail or broker reconciliation.

## Working across sessions
Several Claude Code and Codex sessions may work on this repo. One coordinator thread owns the board, releases and cleanup; task workers stay in their own worktree and report back. The roles, the pointers to each source of truth and the close-out definition are in [CLAUDE.md](../CLAUDE.md) (Codex reads it through `AGENTS.md`). `make sync-check` is the read-only check that main, origin, the deployed tag, the host and the worktrees agree.

## Documentation rules
- Current docs hold current rules and state. Superseded material is deleted (git keeps it) and indexed in HISTORY.md.
- Durable owner decisions go in owner-decisions.md. To-dos go in handoff notes. Design rationale goes in ADRs (`backend/docs/decisions/`), which owner-decisions may supersede.
- DB trading/audit evidence is never deleted as doc cleanup. `backups/` (gitignored) holds local evidence.
- Research access (prod DB read-only, 5-year bars, evaluator in Docker): [research-access.md](research-access.md).
