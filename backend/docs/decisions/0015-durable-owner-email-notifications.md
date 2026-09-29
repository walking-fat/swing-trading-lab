# ADR 0015: Durable owner email notifications before Web Push

## Status

Superseded in part by [owner-decisions](../../../docs/owner-decisions.md) (Email)

> Note (2026-09-28): The daily Paper digest/brief is OFF and there is no Web Push; the outbox and isolated notifier design still hold.

## Context

The authoritative runtime is unattended on Lightsail. Reports already persist
in PostgreSQL, but requiring the owner to SSH or poll the local-only API does
not complete the reporting loop. V1 has one owner, no Live execution path, and
no current P0 real-money exposure. A small private email transport is therefore
more valuable now than building public web sessions and Web Push.

## Decision

- A sixth isolated `notifier` process creates an email outbox item for every new
  advisor report at or after an explicit deployment boundary.
- The outbox is durable and idempotent by report hash, channel, and a one-way
  recipient hash. Delivery attempts have append-only `STARTED`, `SUCCEEDED`,
  and `FAILED` evidence.
- The notifier may read PostgreSQL and hold only SMTP configuration. Its ignored
  mode-600 `.env.notification` file is not loaded by any other service. Compose
  explicitly removes market-data, broker, and OpenAI credentials and keeps all
  execution gates false.
- V1 supports implicit TLS on port 465 only and allowlists Gmail SMTP and the
  `us-west-2` Amazon SES SMTP endpoint. A service-specific credential is entered
  interactively and never accepted as a command-line argument.
- The first delivered artifact is a bounded P3 daily Paper-evidence digest. It
  includes deterministic candidate-status totals, Paper activity, strategy,
  risk and data-quality observations, next review actions, token usage, and the
  deterministic sample-sufficiency gate. It is explicitly not an order
  instruction.
- SMTP delivery is at-least-once. A process failure after the remote server
  accepts a message but before the local success commit may cause a duplicate;
  it must never cause a report to be silently discarded.
- Lightsail instance alarms remain independent of application email. SMS and
  Web Push are deferred until a P0/P1 use case or owner-facing web application
  justifies their additional provider and credential surface.

## Consequences

- The owner receives useful stored analysis without keeping a laptop online.
- Notification failure is visible to the host watchdog and cannot change Paper
  or Live authority.
- The SMTP secret becomes a separate mode-600 server secret and must be rotated
  or revoked independently from broker and OpenAI credentials.
- A future channel can consume the same durable source without changing trading
  logic or treating delivery as execution evidence.
