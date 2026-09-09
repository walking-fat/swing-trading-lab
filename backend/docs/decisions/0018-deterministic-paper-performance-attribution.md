# ADR 0018: Deterministic Paper performance attribution

## Status

Accepted

## Context

The Paper exit supervisor already retrieved and validated Alpaca fill activity,
but it persisted only order snapshots. The advisor also counted the unused M1
`fills` table and treated every `CLOSED` exit event as a closed trade. A future
real Paper fill could therefore be absent from the report, repeated stable
`CLOSED` events could inflate the sample, and the LLM had no deterministic
realized return or R-multiple evidence.

## Decision

- A complete typed exit observation carries only fills belonging to the current
  immutable plan. The worker journals its owning orders first and each Alpaca
  fill second, before the exit transition is derived or applied.
- Fill identity is the broker activity ID. Exact replay is idempotent; changed
  content under the same identity is quarantined and blocks that cycle.
- The advisor reads `paper_fill_observations`, never the unused M1 `fills`
  compatibility table. It groups fills by immutable Trade Plan and intent
  purpose, with `ENTRY` as buy evidence and protective/exit intents as sell
  evidence.
- A closed long Paper trade is complete only when positive, timestamped entry
  and exit fills reconcile to the same quantity, exits do not predate the final
  entry, and the immutable initial stop defines positive risk below weighted
  average entry.
- Gross realized P&L, gross return, and realized R-multiple are deterministic
  arithmetic over those fills. They exclude fees and are stored in the report
  source facts; OpenAI may explain them but may not calculate, override, or turn
  them into an order or strategy change.
- Repeated `CLOSED` events count as one lifecycle. A closed plan with no fills is
  non-executed, not a trade. A closed plan with entry evidence but incomplete or
  incoherent exit evidence is explicitly incomplete and keeps the deterministic
  strategy-review sample gate closed.
- The minimum elapsed-evidence threshold remains 30 complete closed Paper trades
  for the current strategy version. ADR 0021 supersedes the former owner-review
  requirement: reaching this threshold permits deterministic Challenger
  evaluation but does not by itself qualify or promote a strategy.

## Consequences

- Daily reports will distinguish lifecycle closure, non-executed plans,
  complete trades, and incomplete execution evidence.
- Performance is reproducible from immutable broker observations rather than
  model prose or mutable broker UI totals.
- A missing or conflicting fill becomes visible as an evidence-integrity issue
  instead of silently becoming a zero-fill or zero-P&L result.
- The first real Paper canary remains subject to every existing reconciliation,
  protection, circuit-breaker, and manual-real-account boundary.
