# Autonomous Paper operations

Use this after the current deployed handoff and [cloud operations](cloud-operations.md).
This is the stable detailed reference for the central health/release skills. The
[capability matrix](../../../docs/upgrade/operations-capability-matrix.md) separates
observed controls from remaining gaps. L5 owns production changes and the release
harness; L6 owns this reference and `backend/scripts/operations_snapshot.py`.

## Read-only session contract

Start by reading `docs/17-paper-lab-upgrade-program.md`, the current task status,
and component-specific deployed evidence. A stale host Markdown handoff or common
`.release-revision` is not proof of the worker, API, advisor or notifier source.
Use a managed worktree, preserve unrelated edits and compare installed module
hashes to the intended component source (L5 owns component inventory validation).

On the host, from `/opt/swing-trading-assistant`:

```sh
python3 -B backend/scripts/operations_snapshot.py
python3 -B backend/scripts/cloud_healthcheck.py
docker compose -f compose.yaml -f compose.cloud-paper.yaml ps
systemctl is-active swing-healthcheck.timer swing-backup.timer
```

The snapshot is optional until installed by L5. It uses bounded read-only Docker
inspection, a `BEGIN READ ONLY` schema query with a five-second statement timeout,
file metadata/hashes, disk usage and timer reads. It does not run a worker, broker
probe, alert sender, backup, migration or scheduler. It never prints full
configuration or stderr. Exit 1 means collection was incomplete; exit 0 means
collection completed, **not** health, backup validity, expected configuration,
release GO or trading authority. Unknown/missing values remain unknown. It includes
only four authority gate names; use the release harness for complete effective
configuration comparison. Run once per diagnostic session, not as another timer.

Use the existing health result for process and execution status separately:

| Observation | Interpretation and next action |
| --- | --- |
| FULL, closed session | Current closed-session checks passed; not proof of intraday quotes or trading readiness at reopen. |
| PROTECTED_DATA_LIMITED | Check validated protection/reconciliation and unavailable actions. Preserve warning; never relabel as FULL or relax freshness. |
| FAILED / UNHEALTHY | Classify failed checks: process, DB, authority, provider, evidence, protection or reporting. Preserve incident history; route code defect to its owner. |
| Healthy processes, old learning artifacts | Inspect evidence identity and waiting conditions; heartbeat is not learning progress. |
| Provider timeout / stale trade | Report actual capability loss. Do not retry mutations, replace trade time with quote time, change feed/subscription, or restart to erase alert. |

Inspect the smallest useful log interval. The standalone health script reads;
`cloud_health_alert.py` maintains state and may send mail, so do not invoke it as
a read-only diagnostic. Do not use health inspection to change strategy, activate
experiments, clear quarantine or force orders. Preserve broker protection.

## Stalled scheduling, data and learning

Compare the last **due eligible session** with durable completion, not wall-clock
age alone. Weekends/holidays, no signal, ineligible data, exhausted budget and
insufficient promotion samples differ from a dead scheduler. Inspect planner
coverage, advisor report identity (session/model/prompt), hypothesis base strategy,
trial evaluator/data window and current waiting reason. Record `last evidence`,
`expected next condition`, `blocked capability` and owner. Old trials are not new
learning evidence. L1 owns learning-health semantics and fixes; L2 owns exit
contracts; L3 owns recommendations/mail. Do not add an independent eligibility
policy in this diagnostic tool.

A failed evidence collection can be a P1 learning/evidence failure while execution
remains gated separately. Missing history is not repaired by the next good cycle.
For an apparent fixed bug, reproduce the old failure and verify the final actual
entrypoint; if today's provider still fails, report that unresolved dependency.

## Alerts and recovery

T2 policy (docs/18): P1 only for typed safety/liveness root causes after three
consecutive checks plus the cause's sustain window; one email per incident, no
hourly repeat, no P2/restored mail; resolution after five clear checks is logged
in append-only `health-incidents.jsonl` for the weekly digest. Inspect overlapping
worker cycles, not just the latest green sample. Keep
`/var/lib/swing-trading-assistant/health-alert-state.json`, `health-alert-events.jsonl`
and `health-incidents.jsonl`; never reset them to generate recovery.
Application outbox and host mail are separate failure domains. AWS instance alarm
is a third layer: an old documented alarm test does not prove current subscription
or actual delivery; verify that separately when AWS access is available.

## Backup and isolated recovery drill

Existing backup timer runs daily near 08:30 UTC and retains matching dumps for
eight days. Atomic dump publication, nonzero size and `pg_restore --list` check
archive structure; **they do not prove restore success**. Track these separately:
creation success, age, checksum, list validity, isolated restore, application read
compatibility and independent snapshot recovery. A local dump on the host is not
an independent disaster-recovery copy. No RPO/RTO SLA is inferred from the timer.

For a drill, copy one already completed backup read-only to a mode-700 local
directory (files mode 600), verify SHA256 against the host and record timestamp,
size and exact PostgreSQL image. Never create a production backup or restore there
merely to test health. Use an already available compatible local PostgreSQL image,
a unique scratch container, **no network, no ports, no production credentials or
volumes**, and bounded CPU/memory/storage. Example, on the local machine only:

```sh
# Replace the placeholders with the recorded local backup and inspected PG16 image ID.
# Refuse reuse if the unique container name already exists; inspect before cleanup.
docker run -d --name swing-restore-UNIQUE --network none --memory 768m --cpus 1 \
  --mount type=tmpfs,destination=/var/lib/postgresql/data,tmpfs-size=2147483648 \
  -e POSTGRES_HOST_AUTH_METHOD=trust -e POSTGRES_USER=swing -e POSTGRES_DB=swing \
  sha256:RECORDED_LOCAL_PG16_IMAGE_ID
docker exec swing-restore-UNIQUE pg_isready -U swing -d swing
docker exec -i swing-restore-UNIQUE pg_restore -U swing -d swing \
  --no-owner --no-privileges --exit-on-error < /PRIVATE/LOCAL/BACKUP.dump
docker exec swing-restore-UNIQUE psql -X -U swing -d swing -At -v ON_ERROR_STOP=1 \
  -c 'BEGIN READ ONLY; SELECT version_num FROM alembic_version; SELECT count(*) FROM paper_fill_observations; SELECT count(*) FROM paper_exit_events; COMMIT;'
```

`pg_isready` must pass before restore. If it does not, inspect the scratch log and
wait boundedly; do not point the command at production. Record restore exit code,
duration, schema, table/evidence counts and isolation inspection. An exhausted
scratch limit is a failed drill, not a corrupt-backup verdict. For application
compatibility test only read-only readers in the isolated environment; never start
worker/governor/advisor/notifier on restored data. Stop and remove only the exact
owned scratch container after verification, retaining sanitized evidence and the
backup under the release evidence retention policy. A dump restore does not verify
AWS snapshot recovery, credentials, mail or broker reconciliation after disaster.

The 2026-09-27 L6 drill restored the 2026-09-26 dump successfully (see matrix).
That is evidence for that exact dump/image, not certification of all future dumps.
Repeat after backup-format/schema changes and before a high-risk migration when
no sufficiently recent compatible drill is available. L5 schedules/executes any
production backup policy change.

## Serialized release and partial failure

L5 is the sole deployer. Before cutover retain an exclusive host release lock
(e.g. `flock -n` around the entire host release script), reviewed revision/manifest,
both fresh independent GO records, source/module and dependency inventory,
pre/post effective configuration comparison, backup and compatible recovery assets.
The lock must span preflight, cutover, acceptance and cleanup; a busy lock is a
stop, not permission to remove it. A process lock does not replace rechecking the
live baseline after any failed or abandoned release. L5's harness owns enforcement.

Never print `.env`, full `docker inspect`, rendered Compose environment, SMTP
credentials or exception payloads. Compare complete effective environments in
memory, retaining only approved differing names and nonsecret gates. Preserve the
cloud Compose configuration; repository templates are not exports of production.
Pin candidate and rollback image IDs, and preserve component-specific readers and
writers. Keep the existing bounded idle/exposure guard before worker cutover.

| Failure point | Required response |
| --- | --- |
| Before mutation | Retain failure; leave runtime and monitoring intact. No cutover. |
| Backup validation or review mismatch | NO-GO. Obtain valid evidence/fresh reviews; never override for deadline. |
| Migration failed or succeeded before role start failed | Preserve forward schema/history; assess actual head and writes. No automatic dump restore or downgrade. Use compatible containment/forward repair. |
| Some roles updated | Record actual image/source/schema/config per role; don't mark whole release deployed. Re-run compatibility and protected exposure checks before continuation. |
| Acceptance fails | Restore monitoring in `finally`; keep original incident. Roll back only to a schema/history-compatible artifact; otherwise forward repair with fresh review. |
| Monitor paused and script interrupted | L5 inspects in-flight oneshot and deployment state, restores timer boundedly, and records the gap; no alert-state reset. |

Versioned exit history makes old workers unsafe even if a new feature gate is
turned off. Never delete evidence to make rollback pass. Keep a stage journal
under ignored release backups, with operation ID and completed/failed stages.
Exit only after actual entrypoint/natural-cycle acceptance, unaffected-role checks,
active timers and the existing five-minute recovery window. Closed-market limits
remain explicit. Any source/bundle change invalidates previous GO.

## Resources, cost and maintenance

Current Docker logs already rotate at 10 MiB × 3 per container. Inspect `df`, memory,
OOM/restart count, journal and backup growth before proposing changes. Suggested
operator triage triggers (not installed alerts): disk >=80% investigate growth;
>=90% or insufficient headroom for candidate image plus backup defer release;
any OOM/repeated restart investigate. Do not stop protection workers to free RAM.
No automatic broad Docker prune, evidence deletion or new maintenance timer.
L7 handles only ownership-confirmed rebuildable local artifacts after L5 release.

Record actual API token/spend evidence and existing call/token caps; a per-call
limit is not a monthly dollar cap. L1's research budget and deduplication must be
verified independently. Cloud billing alarms, snapshot retention and provider
billing were not accessible in this audit: label them unverified, not absent or
free. New subscriptions/paid tiers, increased quotas and Live/Agentic authority
need separate user authorization. No Kubernetes or new monitoring service is
needed for the observed single-host gaps.
