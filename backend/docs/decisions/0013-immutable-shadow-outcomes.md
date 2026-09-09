# ADR 0013: Immutable Shadow Outcomes

- Status: Accepted
- Date: 2026-09-03

## Context

Paper fills alone describe only the setup selected by the current capacity rule.
They cannot show whether a skipped or rejected candidate later outperformed, so
they are insufficient for comparing selection policy or improving the strategy.
The evidence must also avoid pretending that a mark-to-market observation was a
broker fill.

## Decision

For every non-quarantined Champion evaluation, persist immutable 1-, 3-, 5-, and
10-session forward observations once each horizon matures. Each observation uses
the signal-session close as its reference and records horizon close return,
maximum favorable excursion, and maximum adverse excursion. It is explicitly
labeled `SIGNAL_CLOSE_MARK_TO_MARKET`; it is not a simulated order, fill, or P&L.

Each row binds the first-seen Massive bar hashes for the signal session and every
future session in the horizon. Missing intervening market-session bars defer the
observation rather than silently shortening the horizon. Rows and their audit
events are append-only and idempotent by evaluation and horizon.

The daily OpenAI advisor receives deterministic aggregates by evaluation status
and horizon. It may explain the evidence but cannot alter the outcome rows,
strategy rules, capacity, or order authority.

## Consequences

- Selected, capacity-skipped, and rejected candidates become comparable on the
  same forward-price basis.
- Provider revisions remain separate evidence; an outcome stays reproducible
  against the first-seen bars it originally bound.
- Strategy changes still require owner review and adequate samples; a shadow
  return is not proof that an executable trade could have achieved that return.
