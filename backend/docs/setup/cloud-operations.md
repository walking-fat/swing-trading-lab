# Cloud Operations Runbook

Commands below run from the repository root. Backend source, tests, config and
Python tools now live under `backend/`; container commands run in `/app/backend`.
The root `.env` files, Compose files, deployed backups and state paths stay in place.


## Authoritative runtime

The production path is `/opt/swing-trading-assistant` on the Ubuntu Lightsail
host. The required Compose invocation is always:

```bash
docker compose -f compose.yaml -f compose.cloud-paper.yaml ps
```

Never start the base file alone as the production runtime. The cloud override
is the reviewed authority assignment:

- `planner`: provider reads only; no Paper or Live submission
- `worker`: Alpaca Paper submission only; Live submission rejected
- `governor`: database-only Paper trial, promotion, freeze and rollback authority;
  no provider or broker submission authority
- `advisor`: OpenAI analysis only; no provider or broker credentials
- `notifier`: owner email only; no provider, broker, or OpenAI credentials
- `api`: database read models only; loopback binding
- `postgres`: loopback binding and durable named volume

Paper activation was authorized after two clean Principal reviews, cleanup,
regression and the 0028 host cold-start gate. The cloud override explicitly sets
`STRATEGY_ACTIVATION_ENABLED=true`; changing only `.env` does not override it.
`scripts/cloud_healthcheck.py` verifies the actual governor container environment.
For an intentional suspension, change the effective Compose gate and its expected
health policy together, recreate governor, and verify the resulting environment.
Live execution must remain false in every role.

## Routine read-only checks

```bash
cd /opt/swing-trading-assistant
docker compose -f compose.yaml -f compose.cloud-paper.yaml ps
docker compose -f compose.yaml -f compose.cloud-paper.yaml logs --tail=20 planner
docker compose -f compose.yaml -f compose.cloud-paper.yaml logs --tail=20 worker
docker compose -f compose.yaml -f compose.cloud-paper.yaml logs --tail=20 advisor
docker compose -f compose.yaml -f compose.cloud-paper.yaml logs --tail=20 notifier
sudo journalctl -u swing-healthcheck.service -n 20 --no-pager
sudo journalctl -u swing-backup.service -n 20 --no-pager
```

Read only the smallest useful tail while diagnosing. Routine successful output
does not belong in source-controlled documentation; preserve only a new durable
invariant, incident cause, or permanent safety regression.

The latest advisor report is available only on the host loopback interface:

```bash
curl -s http://127.0.0.1:8000/advisor/latest
curl -s http://127.0.0.1:8000/review/strategy
curl -s http://127.0.0.1:8000/review/recommendations
curl -s http://127.0.0.1:8000/review/opportunities
```

The review endpoints are read-only and carry no provider or execution
credentials. Recommendation responses preserve immutable generation provenance
but revalidate current Paper positions and plan lifecycle before retaining any
actionable Paper-reference status. The separate opportunities endpoint requires
complete signal evidence, not broker holdings/fills or an advisor artifact. Its
conditional research never verifies the current price or real-account suitability.

## Owner-authorized Paper research switch

ADR 0026 authorizes only `research-shallow-pullback-v1` (minimum depth 3%→2%).
This switch was completed on September 8; routine deployments do not repeat it.
For an authorized switch, after the reviewed deployment passes health/source checks,
run this **read-only
preflight** inside the existing non-execution governor role:

```bash
docker compose -p swing-trading-assistant -f compose.yaml -f compose.cloud-paper.yaml \
  exec -T governor python scripts/activate_paper_research.py \
  --approval-reference owner-2026-09-08-shallow-pullback \
  --expected-base-version 1.3.0 \
  --expected-base-parameter-hash 0418757d8dad857383e72b0637361d51829622fc78380b1c0536fcb29515c1dd
```

Only after READY, repeat with `--execute-owner-approved-paper-research`. That
command rechecks safety under locks; DEFERRED must not be bypassed. An active
retry is idempotent; an ended experiment cannot restart with the same command.
This records `EXPERIMENTAL`, preserves the baseline, retires unsubmitted baseline
plans and retains runtime assessment/freeze/rollback. It grants no Live authority
and is not a qualified promotion. A new complete strategy cohort is required
before the opportunity view can become AVAILABLE after switching. The planner's
cadence and durable completion checks are scoped to the resolved release, so a
baseline-processed session must not suppress a newly activated research cohort.
Non-baseline persistence uses the governor's stored strategy UUID, not the
bootstrap identity namespace. Verify actual new-version evaluations after a switch,
not only container health or `/review/strategy`.

Schema 0030 (like 0029) is forward-only. After a migration failure or a post-migration code
failure, stop affected application roles and preserve evidence/backup assets;
older images, including the retained 0029 runtime, cannot satisfy the 0030 exact-head
readiness check. Do not restore an
old dump over newer trading records as an automatic rollback.

## Release packaging

When packaging from macOS, suppress Apple metadata and rely on `.dockerignore`
to exclude any residual `._*` files. The release archive must never include any
`.env*` file, `.git`, local databases or dumps, backups, caches, or virtual
environments. Inspect the archive for AppleDouble names before upload:

```bash
COPYFILE_DISABLE=1 tar --no-xattrs \
  --exclude=.git --exclude='.env*' --exclude=.venv \
  --exclude=__pycache__ --exclude=.pytest_cache --exclude=.mypy_cache \
  --exclude=.ruff_cache --exclude=postgres-data --exclude=data \
  --exclude=backups --exclude='*.dump' \
  -czf /tmp/swing-trading-assistant-release.tgz .
tar -tzf /tmp/swing-trading-assistant-release.tgz | rg '(^|/)\._'
```

The final inspection should have no output. Preserve the existing mode-600
cloud `.env` and `.env.notification`; do not place either file in a release
archive or Docker build context.

Uploaded archives and one-off deployment scripts in `/tmp` are disposable after
the matching tracked checkpoint is deployed, the post-deployment health check
passes, and a validated database backup is retained. They are not rollback
state. Do not remove the active application directory, `.env` files, database
volume, health-alert state/events, or retained backups as part of this cleanup.

Prefer uploading a deployment script and executing it as a host file instead of
streaming it over SSH standard input. If a script is streamed, every one-shot
Compose command must disable the pseudo-terminal and explicitly detach its
standard input. Run migrations as
`docker compose ... run --rm -T migrate </dev/null`. `-T` alone is insufficient
with current Docker Compose: the migration container can still consume the
unread remainder of a streamed script, leaving a valid migration with the old
application containers still running.

## Scheduling and recovery

- Planner and Paper executor are long-running restartable containers.
- Advisor checks for a newly processed signal session every five minutes and
  calls OpenAI at most once for the same session/model/prompt identity.
- `swing-healthcheck.timer` checks the runtime every minute.
- `swing-backup.timer` creates a validated database dump at 08:30 UTC daily.
- Lightsail automatic snapshots are scheduled around 09:00 UTC.
- External Codex review is optional and has no standing scheduled runtime
  responsibility. The Lightsail processes, systemd watchdog, native AWS alarm,
  durable email notifier, and backup timer operate independently of any local
  task.

An unexpected position/order, incomplete reconciliation, missing protection,
stale evidence, or failed authority check is a reason to stop new Paper entries.
Never repair a discrepancy by editing or deleting audit/journal rows.

Broker observation must continue even when candidate execution context, portfolio
commitment or known-order evidence is incomplete. The read-only fallback has no
candidate and cannot authorize an entry; its checkpoint remains `MISMATCH` until
authoritative journal/broker facts agree. Idle refresh is due after 60 seconds,
within the private UI's unchanged 120-second freshness threshold.

Initial protection belongs to entry recovery before exit ownership freezes fills.
The September 10 repair recognizes only the exact pristine historical
`UNPROTECTED_POSITION` / `EXIT_TRANSITION_NOT_ACTIONABLE` quarantine. After fresh
complete broker facts confirm the normal entry workflow's full planned stop, it
may append a command-free `INITIAL_PROTECTION` event. This is not a general
unquarantine procedure; all other quarantine evidence remains blocked.

An IEX quote can be fresh while its last trade is older than the exit policy's
five-second limit. `EXIT_FACTS_UNAVAILABLE` then represents genuine degraded
dynamic-exit evidence, not a crashed worker or proof of missing broker protection.
Verify the broker GTC stop separately. Do not substitute quote time for trade
time, relax freshness, or suppress the health alert merely to obtain green status.

Outside regular sessions, dynamic-exit prices are not expected to remain fresh.
The worker uses a separate broker-only closed-session assessment: a fresh broker
clock and agreeing calendar, complete order/fill/position evidence, and exact
standing stop coverage for a stable INITIAL_PROTECTION/RUNNER position. This
does not claim current market evidence or append an exit transition. Missing or
mismatched protection, emergencies, quarantine and pending exit actions still
block and alert. Reopening requires the unchanged fresh intraday evidence path.

Database dumps matching `swing-YYYYMMDDTHHMMSSZ.dump` have an automated eight-day
retention policy. Docker and journald output are operational diagnostics rather
than trading evidence; inspect disk usage periodically and configure bounded
rotation before either becomes material. Never substitute log retention for the
immutable PostgreSQL evidence or validated backup policy.

Evidence-collection failures recorded as `EXECUTION_DIAGNOSTIC_FAILED_CLOSED`
also enter the application notification outbox as P1, deduplicated by sanitized
failure code and UTC date. These alerts do not claim that all Paper trading has
stopped: missing learning evidence blocks its own qualification path, while
execution remains subject to the ordinary safety gates. Database/notifier outages
are covered by the independent host checks below. Caught evidence failures also
appear in the worker's
`reason_codes`, so otherwise idle execution health is unhealthy even if its audit
write fails. A successful retry clears current-cycle degradation; it does not
restore missing historical coverage. Do not restart merely to erase an alert.

The host health wrapper treats an explicit absence of a pending or triggered
plan as an expected idle state. It sends an immediate P1 email for a new or changed
application failure, repeats an unchanged failure after one hour, and sends one
P2 recovery email only after five minutes of consecutive healthy checks. A failed
check, non-increasing timestamp, or gap over two minutes resets that window;
failure resets are persisted even if email delivery fails. Brief good samples
retain the incident and hourly failure-notification clock. Each host check reads
all worker cycles in an overlapping two-minute history, not just the latest
sample; a failed 30-second cycle between minute polls must prevent recovery.
Observation timestamps are taken after collection. `worker_heartbeat`
reports current process output; separate `worker_execution_health` retains the
strict full-readiness result. ADR0029 adds only a validated bounded-protection
`degraded` category: the boolean remains false, affected symbols/as-of are explicit,
and the monitor sends a transition-deduplicated P2 warning, never full recovery.
Any actual failed gate or missing/malformed proof remains P1. Downgrading an
existing critical incident requires five gap-aware noncritical minutes; full
recovery independently requires five fully current minutes. SMTP failures retain
retryable incident state. Host authentication failures and server disconnects persist
a 15-minute delivery cooldown; minute health observations and recovery tracking
continue. Changed incidents cannot bypass the cooldown. Failed or deferred delivery
does not advance the last successful notification time or acknowledge recovery.
Successful delivery clears the deadline. Normal failed attempts expose only an
allowlisted exception class, numeric SMTP reply code and leading enhanced status;
never log server reply text, addresses or credentials. The application notifier
retains its existing per-message backoff and durable backlog. A disconnect alone
does not prove invalid credentials. Explicit warning exits zero; pending critical incidents
and notification failures exit nonzero. Diagnostics never grant this classification.
It deliberately runs outside Compose so PostgreSQL or the
notifier can fail without suppressing the alert. Its sanitized root-only state
and append-only event journal are:

```text
/var/lib/swing-trading-assistant/health-alert-state.json
/var/lib/swing-trading-assistant/health-alert-events.jsonl
```

Host-monitor-only updates replace the two reviewed health scripts with the timer
paused and any in-flight oneshot completed, then restore the timer. Preserve state,
events and SMTP configuration; do not restart trading/UI containers or reset state
to simulate recovery. `.host-monitor-revision` tracks these scripts separately
from the application image's `.release-revision`.
Install the ADR0029 host consumer before the new worker proof producer. Its alert
state adds a degradation status and separate noncritical/retry fields. Keep the
old scripts and a state backup, but never restore an old recovery clock after a
new failure: rollback to a two-state reader requires conservatively translating
any degraded/unresolved incident to unhealthy with recovery cleared, or retaining
the compatible new consumer. Trading journals and notification events are not reset.
For a worker-only overlay, `.worker-revision` records that role's exact source
revision; other roles may remain on the common base. Acceptance must exercise
the deployed `python -m` entrypoint, not just imported functions. During a scoped
cutover, resume the paused monitor after a bounded first-cycle check, including
when that check fails; always restore its timer on deployment errors.

Inspect only metadata or sanitized content; never print `.env.notification`:

```bash
sudo systemctl status swing-healthcheck.timer --no-pager
sudo stat -c '%a %U:%G %n' \
  /var/lib/swing-trading-assistant \
  /var/lib/swing-trading-assistant/health-alert-state.json \
  /var/lib/swing-trading-assistant/health-alert-events.jsonl
sudo tail -n 20 /var/lib/swing-trading-assistant/health-alert-events.jsonl
```

## Notification state

The regional Lightsail email contact is confirmed. The instance
`StatusCheckFailed` alarm is enabled with a `>= 1` threshold for one occurrence
within five minutes, email delivery, and tested alarm delivery. This covers
whole-instance failure, which the host watchdog cannot self-report. The
independent host watchdog covers container, heartbeat, authority, API, backup,
and notifier health and does not depend on the application notifier. Native AWS
alarm subjects are outside the application-owned `[Swing Paper]` prefix
contract.

The application notifier delivers the newest and all subsequent advisor
reports plus immutable Paper order, fill, protection, exit, closure, and
quarantine lifecycle evidence at or after its explicit UTC boundary. Normal
Paper progression is P2; unknown, quarantined, or discrepancy-bearing evidence
is P1 and requests owner review. For Gmail, create a revocable app password and
configure it interactively on the host; never paste it into chat, source, logs,
a command-line argument, or shell history:

```bash
cd /opt/swing-trading-assistant
sudo python3 backend/scripts/configure_owner_email.py \
  --email OWNER_EMAIL \
  --not-before FIRST_REPORT_UTC
test "$(stat -c '%a' .env.notification)" = 600
docker compose -f compose.yaml -f compose.cloud-paper.yaml up -d notifier
```

The prompt hides the app password. The script atomically preserves the ignored
`.env.notification` at mode 600; no other service loads this file. Confirm
delivery in both the mailbox and the append-only
`notification_delivery_events` journal. SMTP is at-least-once, so a crash in
the narrow remote-accept/local-commit interval may produce a duplicate email.

Every application email subject is required to start with `[Swing Paper]`.
The SMTP boundary fails closed before connecting if the prefix is absent, so an
owner Gmail filter may safely use that subject prefix. During early operation,
apply the `Swing Paper` label without `Skip the Inbox`; archive-only routing can
be enabled later after urgent alert behavior is separately established.

## Paper fill and performance evidence

The Paper worker persists each current-plan Alpaca fill to
`paper_fill_observations` before an exit observation can advance the state
machine. Do not backfill, edit, or delete these rows manually. Advisor reports
derive gross realized P&L, return, and R only from complete quantity-reconciled
entry/exit fills; a missing or conflicting fill is an evidence incident, not a
zero-P&L trade. OpenAI explains the deterministic result and has no calculation,
promotion, or broker authority.

## Safety invariant

`LIVE_EXECUTION_ENABLED=true` is rejected by configuration and no real-broker
submission adapter exists. OpenAI output is an untrusted explanatory artifact.
It cannot create a signal, change prices or sizing, submit an order, or promote
a strategy version.


## Preserve effective configuration during component releases

The checked-in `compose.cloud-paper.yaml` is a configurable template, not an
export of the running host's configuration. Derive bounded production edits from
the retained current cloud Compose file, changing only reviewed settings. Do not
replace it with a locally rendered template. Before stopping a worker, resolve
Compose against the actual cloud project and merge its environment with the
pinned candidate image environment. Require exact equality to the previous
container environment plus the explicitly approved changes; compare credentials
in memory and retain only hashes or nonsecret differing key names/boolean values.

The September23 B2 rollout initially detected `CANCELLATION_STUDY_ENABLED=false`
from the template instead of the cloud's existing `true`. Its reviewed fallback
restored C2 worker while retaining schema0035 and compatible API/UI. The bounded
resume preserves the cloud value and adds only
`ACTION_SPECIFIC_EXIT_EVIDENCE_ENABLED=true` to the worker. This does not authorize
changing generic defaults or planner configuration. Worker Live remains false;
Paper submission and provider connectivity retain their existing true values.
API/UI retain their disabled execution authority.

Schema0035 is forward-only. Disabling new action-specific admissions does not
make existing versioned recovery chains readable by old workers. Keep compatible
API/UI readers. Old-worker fallback requires a safely quiescent writer plus
zero new-format history; otherwise use the reviewed compatible containment or
forward-repair path. Never downgrade the database or delete evidence to roll back.


## Closed-session consume-expiry repair

A closed-session collection can pass its original five-second lifetime check,
then expire during the local lifecycle/emergency recheck before journaling.
The worker may make one complete read-only recollection per holding in that
case. Both clocks must show elapsed expiry without skew; missing/malformed,
slow-assembly, reopened-session and changed-local-state evidence does not select
this retry. The original proof is discarded, and the replacement must pass the
same lifecycle, emergency, identity, protection, freshness and post-journal checks.
A non-closed replacement cannot enter the dynamic exit path in that cycle.
A failed replacement remains blocked; post-journal expiry is not retried.

Provider timeouts remain real degraded execution evidence. Do not retry broker
mutations, relax the five-second limit, erase incident history, or restart solely
to clear those alerts. Closed-session acceptance does not establish intraday
market-data availability.

The local Codex skill `swing-bugfix-release` standardizes incident diagnosis,
regression, Go/No-Go, authorized release and post-deployment verification. It is
installed at `~/.codex/skills/swing-bugfix-release/SKILL.md`.
