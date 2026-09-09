# ADR 0019: All-candidate deterministic decision diagnostics

## Status

Accepted; daily prose scope superseded by ADR 0023

## Context

The Champion evaluator already stores an immutable `features` object inside
every strategy-evaluation decision snapshot. That evidence includes universe
admission facts, trend values, pivot and pullback measurements when available,
confirmation predicates, risk-distance inputs, regime history, and ranking or
portfolio-selection facts where applicable. The advisor input previously
discarded this object and supplied only rejection reason codes plus an
executable `candidate` payload. Because rejected evaluations correctly have a
null executable payload, the analysis could not distinguish a near miss from a
material failure or evaluate threshold behavior over time.

## Decision

- Supply the persisted `features` object to the advisor as
  `decision_diagnostics` for every `ACCEPTED`, `CAPACITY_SKIPPED`, and
  `REJECTED` evaluation.
- Keep `candidate` semantically separate. It is an executable setup payload and
  may legitimately be null; its absence does not mean diagnostic evidence is
  absent.
- Fail the advisor cycle closed if a current evaluation's diagnostic snapshot
  is missing or malformed instead of silently producing a partial report.
- Preserve the original immutable numbers. The advisor may explain them but
  must not recalculate critical values, alter deterministic status, rank or
  admit a symbol, change a threshold, or authorize an order.
- Version the prompt as `daily-paper-evidence-v7`, so the corrected evidence
  contract produces a new append-only report without modifying earlier reports.

## Consequences

Rejected and capacity-skipped symbols become usable evidence for longitudinal
threshold and missed-opportunity analysis rather than reason-code counts alone.
The change requires no migration and does not modify strategy decisions,
portfolio policy, broker authority, or historical evaluation rows. Input token
usage increases because the complete evidence is intentionally retained.
