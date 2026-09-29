# ADR 0017: Paper lifecycle owner notifications from immutable journals

## Status

Superseded in part by [owner-decisions](../../../docs/owner-decisions.md) (Email)

> Note (2026-09-28): Routine intent/exit lifecycle mail is OFF; only the safety sources are sent.

## Context

ADR 0015 completed durable delivery for daily advisor reports, and ADR 0016
made host-health alerts independent of the application notifier. Neither path
gave the owner timely evidence that an unattended Paper order was acknowledged,
filled, protected, closed, rejected, or quarantined. Database-only lifecycle
evidence is auditable but is not an adequate owner notification loop.

## Decision

- The existing isolated notifier reads immutable `order_intent_events` and
  `paper_exit_events` after the configured notification boundary and creates
  durable email outbox items. It never reads broker credentials or initiates a
  broker action.
- Each qualifying order-intent event is deduplicated by its immutable event ID,
  channel, and recipient hash. Exit notifications use only the first immutable
  occurrence of each plan phase so repeated stable observations do not create
  email noise.
- Normal Paper acknowledgements, fills, protection, exit progression, closure,
  rejection, expiry, and cancellation are P2 evidence. Unknown, quarantined, or
  discrepancy-bearing states are P1 and explicitly request owner review.
- Every message begins with `[Swing Paper]`, contains bounded sanitized plan
  evidence, identifies itself as Paper-only, and states that real-account
  execution remains manual.
- SMTP remains at-least-once and uses the same append-only delivery-attempt
  journal defined by ADR 0015. Notification delivery never becomes execution
  evidence and cannot weaken any reconciliation or circuit-breaker gate.

## Consequences

- The owner can observe the first real Paper lifecycle without polling the
  database or broker UI.
- Restarting the notifier does not resend already-enqueued lifecycle events,
  except for the documented narrow SMTP-accept/local-commit duplicate window.
- A lifecycle mail failure is visible through the existing notifier health path
  but cannot submit, cancel, or modify a Paper or real-account order.
