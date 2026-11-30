# ADR 0016: Independent host health alerts with safe repetition

## Status

Superseded in part by T2 (2026-09-27) and T12 ([HISTORY](../../../docs/upgrade/HISTORY.md))

> Note (2026-09-28): One `[swing] UNHEALTHY — <cause>` mail per incident after a 3-check debounce; no hourly repeat, degraded or recovery mail; plus a healthchecks.io dead-man heartbeat (`backend/scripts/cloud_health_alert.py`).
>
> Note (2026-11-30, W-33, owner decision): exception: a degraded `cycle:<role>` incident open 4 h sends one `[Swing] UNHEALTHY — cycle:<role>` mail (see docs/owner-decisions.md, Email).

## Context

The durable application notifier is deliberately isolated and depends on both
PostgreSQL and its own container. It can deliver advisor reports, but it cannot
reliably report that PostgreSQL, Docker, the notifier, or another required
container has failed. The unattended Lightsail runtime needs an owner-visible
P1 path that remains available while the host, network, and systemd are still
operational.

## Decision

- The existing root systemd health timer invokes a standard-library-only host
  wrapper every minute. The wrapper checks container state, role authority,
  heartbeats, API readiness, and backup freshness without depending on the
  application notifier or PostgreSQL.
- Expected inactivity such as no pending plan or no triggered plan remains
  healthy. The worker emits `NO_PENDING_PLAN` before broker preflight, while a
  pending plan whose execution context cannot be verified fails closed.
  Reconciliation, recovery, protection, authority, account-snapshot, or
  kill-switch failures are P1 conditions even when the worker otherwise reports
  a controlled block.
- The wrapper reads the already reviewed root-owned SMTP file and persists only
  sanitized check identifiers in a root-only host state directory. It never
  writes the SMTP credential to state, events, or output.
- The first failure, a changed failure set, and an unresolved failure after one
  hour send a `[Swing Paper] P1` email. Recovery sends one `[Swing Paper] P2`
  email. A failed email attempt does not advance state, so the timer retries.
- Delivery events are appended to a host journal independently of the database
  before notification state advances. SMTP remains at-least-once; a narrow
  remote-accept/local-state failure can produce a duplicate but cannot silently
  suppress the next retry.
- This watchdog cannot report loss of the whole instance, host networking, or
  systemd itself. A native Lightsail `StatusCheckFailed` alarm with an external
  AWS-managed delivery path remains required for that failure class.

## Consequences

- Application-level failures become visible without relying on the component
  that failed.
- A healthy market-closed worker does not page the owner, while safety freezes
  do.
- Root is intentionally required to access both Docker and the separate SMTP
  secret; systemd restricts filesystem writes to the root-only health-state
  directory and makes the application tree read-only.
- Email is the only implemented urgent application channel in the current
  single-owner, Paper-only deployment. A second channel remains deferred until
  real-money exposure or measured email-delivery risk justifies it.
