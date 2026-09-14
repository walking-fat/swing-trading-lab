# ADR 0028: Bounded execution diagnostics

- Status: Accepted
- Date: 2026-09-14

## Context

Recurring Paper execution-health alerts identify EXIT_FACTS_UNAVAILABLE but do
not retain the underlying request, parser or freshness failure. The owner
approved diagnostics, timing, correlation, retained incident history and clearer
existing alerts. This change adds evidence, not execution authority.

## Decision

The worker creates a UUID per cycle and identifies its deployed source revision
through EXECUTION_DIAGNOSTICS_REVISION (validated hash, otherwise unknown).
A start event records an unfinished cycle without counting as a heartbeat.
Existing complete cycle reports retain their status, reasons and authority fields.

Collector stages identify broker orders/fills/positions/clock, calendar, history,
events, market snapshots, assembly and exit validation. Existing HTTP reads
record timeout class, transport failure, status, slow-request duration and parser
failures. Provider response text, credentials, headers, full URLs and account or
order IDs are excluded. Freshness diagnostics include quote/trade/full-observation
ages, spread and applicable limits. Rejected degraded exits identify the failing
invariant group. Diagnostic timestamps do not replace policy clocks or evidence.

Only a worker-owned context emits. Records use fixed stage/reason/provider
allowlists and bounded finite numeric fields. At most 256 diagnostic records are
buffered during a cycle, then flushed after the ordinary cycle report; one extra
terminal record always carries total duration and the dropped-record count.
A failed output sink cannot retry an order or alter an observation result.
No diagnostic record can qualify a challenger, refresh execution evidence, or
clear an execution gate. Original broker retry behavior is unchanged.

The independent host parser recognizes versioned diagnostic/start envelopes
separately from cycle reports. A malformed cycle with report fields cannot hide
behind an event marker. The health-alert wrapper retains sanitized records in
/var/lib/swing-trading-assistant/execution-diagnostics.jsonl across container
replacement. Retention is up to 30 days, subject to a 10 MiB cap (older records
may therefore expire sooner). Atomic mode-0600 writes, deduplication and pruning
apply only to this diagnostic file, never to trading or notification journals.
Existing P1 messages show up to three recent diagnostic observations; notification
cadence, recovery windows and health thresholds remain unchanged. An observation
is not necessarily the decisive cause of every failed cycle.

## Verification and operations

PS-070 tests HTTP errors, timeouts, malformed bodies and fills, stale quotes,
slow reads, correlation, bounded truncation, secret suppression, failed sinks,
producer/consumer compatibility, false-heartbeat prevention and host retention.
Full acceptance: 1,193 tests passed with both PostgreSQL groups on a fresh
0001-to-0030 disposable database; no skips. Ruff and strict mypy cover backend
and host scripts. Independent source review passed 259 focused tests.

Deploy the backward-compatible host parser before starting the new worker.
Preserve current image/source rollback assets and validate the actual image with
mock-only HTTP, disabled submission and no network or database writes. Verify
real protective orders separately with GET-only broker requests. Ordinary worker
cycles provide production diagnostic evidence after deployment. This change
neither promises continuously green execution health nor changes market-data
subscriptions, freshness limits, strategy parameters or Live-disabled authority.
