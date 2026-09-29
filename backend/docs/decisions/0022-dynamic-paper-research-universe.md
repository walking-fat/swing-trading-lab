# ADR 0022: Dynamic 100-symbol Paper research universe

Status: Accepted

> Note (2026-09-28): Capacity is now 15 positions (sizing `champion-paper-research-15-v2`, T5).

## Decision

The daily Champion Paper research universe contains every reviewed 54-symbol
anchor plus up to 46 deterministically selected dynamic equities. Dynamic
members require a complete full-market discovery record, verified US common-
stock identity, 252 complete sessions, price of at least USD 10, and 20-session
median dollar volume of at least USD 50 million. Each daily release is immutable,
Paper-only, hash-bound, and explicitly grants no Live authority.

The broker-backed Paper portfolio may hold at most 12 positions from one signal
cohort. Per-position risk remains 0.25% of equity and notional remains capped at
10%. Aggregate planned risk is capped at 3% and gross planned notional at 100%,
with no more than five positions per bucket, two technology ETFs, and a 0.95
pairwise-correlation ceiling.

All evaluated symbols retain deterministic accepted/rejected/capacity evidence
and multi-horizon shadow outcomes. Expanding research capacity does not weaken
entry triggers, event checks, reconciliation, protection, or circuit breakers.

## Consequences

- The 54 anchors provide continuity while daily dynamic members reduce sampling
  bias and increase the chance of observing valid setups.
- A 100-symbol research universe does not authorize 100 simultaneous positions.
- Existing unsubmitted three-slot plans are retired during the forward migration
  rather than inheriting broader authority.
- This supersedes the capacity decision in ADR 0014 and the permanently
  non-executable disposition of qualified nominations in ADR 0020. Discovery and
  raw assessment records remain non-executable; only a separate daily release
  grants Paper authority.
