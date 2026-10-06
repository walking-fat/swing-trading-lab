# Cloud Operations Runbook

Commands below run from the repository root. Backend source, tests, config and
Python tools now live under `backend/`; container commands run in `/app/backend`.
The root `.env` files, Compose files, deployed backups and state paths stay in place.


## Authoritative runtime

The production path is `/opt/swing-trading-assistant` on the Ubuntu Lightsail
host. The required Compose invocation is always:

```bash
docker compose -p swing-trading-assistant -f compose.yaml -f compose.cloud-paper.yaml ps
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
docker compose -p swing-trading-assistant -f compose.yaml -f compose.cloud-paper.yaml ps
docker compose -p swing-trading-assistant -f compose.yaml -f compose.cloud-paper.yaml logs --tail=20 planner
docker compose -p swing-trading-assistant -f compose.yaml -f compose.cloud-paper.yaml logs --tail=20 worker
docker compose -p swing-trading-assistant -f compose.yaml -f compose.cloud-paper.yaml logs --tail=20 advisor
docker compose -p swing-trading-assistant -f compose.yaml -f compose.cloud-paper.yaml logs --tail=20 notifier
sudo journalctl -u swing-healthcheck.service -n 20 --no-pager
sudo journalctl -u swing-backup.service -n 20 --no-pager
sudo journalctl -u swing-dividends.service -n 20 --no-pager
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

ADR 0026 authorized only `research-shallow-pullback-v1` (minimum depth 3%→2%).
This one-off switch was completed on September 8. Its script
(`scripts/activate_paper_research.py`) was removed in T4 (2026-09-28); see git
history. Strategy changes now go through the governor's Paper autopilot
([trading and risk policy](../02-trading-and-risk-policy.md)).

Schema 0030 (like 0029) is forward-only. After a migration failure or a post-migration code
failure, stop affected application roles and preserve evidence/backup assets;
older images, including the retained 0029 runtime, cannot satisfy the 0030 exact-head
readiness check. Do not restore an
old dump over newer trading records as an automatic rollback.

## Releases

Releases follow `.claude/skills/swing-release/SKILL.md` and
[tools/release/authority.md](../../../tools/release/authority.md):
`stage_release.py` builds the tree tarball and the offline `:stage-<rev12>` image
(no `.env*`, `.git`, dumps, backups or caches), then affected roles are recreated with
`docker compose -p swing-trading-assistant -f compose.yaml -f compose.cloud-paper.yaml up -d --no-deps <role>`,
each role's `/opt/swing-trading-assistant/.<role>-revision` marker is updated and
`tools/release/accept_window.py --minutes 5` must pass. Preserve the mode-600 cloud
`.env` and `.env.notification`; never put them in a release archive or build context.
When syncing the tree, exclude `/.env.example` (it changes the baseline env hash).

If a one-shot Compose command runs from a streamed script, detach its stdin:
`docker compose ... run --rm -T migrate </dev/null` (`-T` alone lets the container
consume the rest of the script).

## Scheduling and recovery

- Planner and Paper executor are long-running restartable containers.
- Advisor checks for a newly processed signal session every five minutes and
  calls OpenAI at most once for the same session/model/prompt identity.
- `swing-healthcheck.timer` checks the runtime every minute.
- `swing-backup.timer` creates a validated database dump at 08:30 UTC daily.
- `swing-dividends.timer` refreshes and validates benchmark dividends at 11:00
  UTC on days 25-31 and 1-7 (reports in `backups/dividends/`).
- Lightsail automatic snapshots are scheduled around 09:00 UTC.
- The healthcheck timer pings the healthchecks.io dead-man URL hourly
  (`DEADMAN_PING_URL` in `.env.notification`; 1 h period, 2 h grace), so a host
  that cannot send its own mail is still noticed.
- The Lightsail processes, systemd watchdog, native AWS alarm, durable email
  notifier, and backup timer operate independently of any local task.

An unexpected position/order, incomplete reconciliation, missing protection,
stale evidence, or failed authority check is a reason to stop new Paper entries.
Never repair a discrepancy by editing or deleting audit/journal rows.

Broker observation must continue even when candidate execution context, portfolio
commitment or known-order evidence is incomplete. The read-only fallback has no
candidate and cannot authorize an entry; its checkpoint remains `MISMATCH` until
authoritative journal/broker facts agree. Idle refresh is due after 60 seconds.

Initial protection belongs to entry recovery before exit ownership freezes fills.
The September 10 repair recognizes only the exact pristine historical
`UNPROTECTED_POSITION` / `EXIT_TRANSITION_NOT_ACTIONABLE` quarantine. After fresh
complete broker facts confirm the normal entry workflow's full planned stop, it
may append a command-free `INITIAL_PROTECTION` event. This is not a general
unquarantine procedure; all other quarantine evidence remains blocked.

Order submission is gated on quote age <= 5 s only (owner decision, 2026-09-27);
a sparse IEX last trade is priced from the fresh quote midpoint. Stale facts make the
cycle `SKIPPED_STALE_DATA` (counted, retried next cycle), not an incident. Missing
required exit data for more than 15 minutes in the regular session still pages (T12).
Verify the broker GTC stop separately; do not relax freshness or suppress an alert
merely to obtain green status.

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

The host health wrapper follows the T2 policy (2026-09-27) as amended by T12 (2026-09-28).
`scripts.cloud_healthcheck.classify` maps each minute's observation to root-cause
conditions. Only these are `critical` (host `unhealthy`): a role process down or
its heartbeat missing beyond its window (worker/planner/notifier 10 min, advisor
15 min, governor 30 min = poll + worst-case cycle + margin); PostgreSQL down;
`/health/ready` failing for 10 min (10 s probe timeout); an open position without
matching broker protection; a reconciliation mismatch sustained 10 min; a
broker/provider (or SMTP) authentication failure; a required exit blocked, or required
exit data missing (stale-tagged or not), for 15 min during the regular session.
Everything else (worker cycle failures, planner coverage, gate drift, backup older
than 26 h, required exits outside the session) is `degraded`: logged, not mailed. Stale market data is not a health signal:
the worker records `SKIPPED_STALE_DATA` and retries next cycle.
`scripts.cloud_health_alert` pages only after a root cause persists for three
consecutive checks (gaps over three minutes restart the count) and its sustain
window. It sends one `[Swing] UNHEALTHY — <cause>` email per incident (`HEALTH_INCIDENT`
is IMMEDIATE-only): no hourly repeat, no degraded, no restored mail. Incidents (critical and degraded) open and resolve (five clear checks) in the
append-only `health-incidents.jsonl`, which also receives one `STALE_DATA_DAILY`
counter row per trading day. SMTP authentication failures and disconnects set a
15-minute delivery cooldown; the incident stays unnotified until delivery succeeds.
Only fixed vocabulary is emailed or logged, never server replies or credentials.
Pre-T2 `health-alert-state.json` is ignored on first run (incidents re-debounce).
`python -m scripts.replay_health_journal <journal.json>` replays exported
`journalctl -o json --all` output through the same classifier offline.
It deliberately runs outside Compose so PostgreSQL or the
notifier can fail without suppressing the alert. Its sanitized root-only state
and append-only event journal are:

```text
/var/lib/swing-trading-assistant/health-alert-state.json
/var/lib/swing-trading-assistant/health-alert-events.jsonl
/var/lib/swing-trading-assistant/health-incidents.jsonl
```

Host-monitor-only updates replace the two reviewed health scripts with the timer
paused and any in-flight oneshot completed, then restore the timer. Preserve state,
events and SMTP configuration; do not restart trading containers or reset state
to simulate recovery. `.host-monitor-revision` tracks these scripts separately
from the per-role `.<role>-revision` markers.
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
alarm subjects are outside the application-owned subject prefixes.

The application notifier sends only IMMEDIATE sources from
`notification_policy.py` (owner decisions, "Email"): strategy
promotion/rollback/freeze, owner BUY and its withdrawal/expiry, owner exit
advice, safety events and the monthly scorecard. Daily brief, weekly digest and
routine Paper fill/exit/diagnostic mail are OFF; their evidence is still persisted.
`NOTIFICATION_POLICY_<KEY>` in `.env.notification` overrides a default (safety keys
cannot be OFF). For Gmail, create a revocable app password and
configure it interactively on the host; never paste it into chat, source, logs,
a command-line argument, or shell history:

```bash
cd /opt/swing-trading-assistant
sudo python3 backend/scripts/configure_owner_email.py \
  --email OWNER_EMAIL \
  --not-before FIRST_REPORT_UTC
test "$(stat -c '%a' .env.notification)" = 600
docker compose -p swing-trading-assistant -f compose.yaml -f compose.cloud-paper.yaml up -d notifier
```

The prompt hides the app password. The script atomically preserves the ignored
`.env.notification` at mode 600; no other service loads this file. Confirm
delivery in both the mailbox and the append-only
`notification_delivery_events` journal. SMTP is at-least-once, so a crash in
the narrow remote-accept/local-commit interval may produce a duplicate email.

Application subjects start with `[Swing]` (owner mail, host health; lower-case
`[swing]` before 2026-10-01) or the legacy `[Swing Paper]`. The SMTP boundary
(`SmtpEmailSender.send`) fails closed before connecting if the prefix is absent;
it accepts `[Swing] `, `[swing] ` (in-flight outbox rows) and `[Swing Paper] `.
Host health mail is sent by `cloud_health_alert.py`, not by this sender.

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

Diagnosis and releases: `.claude/skills/swing-release/SKILL.md` (the Codex skill
`swing-bugfix-release` in `tools/skills/` points to it).
