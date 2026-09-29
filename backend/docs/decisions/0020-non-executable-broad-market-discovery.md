# ADR 0020: Non-executable broad-market discovery queue

- Status: Superseded in part by ADR 0021 and ADR 0022
- Date: 2026-09-03

## Context

The reviewed 54-symbol Core Universe is large enough to operate the initial
Champion Paper loop, but a fixed list cannot discover changing leadership or
provide evidence for controlled universe review. Expanding the broker-eligible
manifest directly from a daily screen would mix discovery with execution
authority and make historical membership difficult to audit.

Massive exposes a read-only full U.S. stock-market snapshot in one response.
The live Stocks Starter probe returned 13,158 non-OTC records without
pagination. Its current response places the nanosecond observation time in the
top-level `updated` field; the nested `day` object does not contain an aggregate
timestamp. It also contains distinct mixed-case identifiers that collide after
the uppercase normalization required by our broker-facing symbol model (for
example `BCPC`/`BCpC`). Production parsing follows the observed and tested
schema rather than assuming the documentation example is exact.

## Decision

- The PLAN_ONLY planner may read one non-OTC Massive full-market snapshot after
  the signal session is complete. No other service receives this capability.
- The first-stage discovery screen excludes current Core symbols, observations
  from another exchange-local session, prices below USD 10, and current-session
  dollar volume below USD 50 million. It deterministically retains at most the
  100 most liquid remaining symbols.
- Every complete run, its raw provider payload, aggregate exclusion counts, and
  bounded nominations are persisted as immutable evidence under discovery
  version `massive-full-market-liquidity-v1`.
- Exact duplicate provider identifiers invalidate the response. Distinct raw
  identifiers that collide after uppercase normalization are all quarantined as
  `AMBIGUOUS_NORMALIZED_SYMBOL`; the system neither merges nor nominates them.
- A nomination is explicitly `NOMINATED_PROFILE_AND_HISTORY_PENDING`. It is not
  a Trade Plan, strategy evaluation, Core membership, Paper order candidate, or
  Live recommendation.
- A later stage must validate instrument type, 252 complete sessions, 20-session
  median dollar volume, corporate actions, spread, and strategy-relevant
  history before proposing a weekly versioned manifest change. Under ADR 0021,
  an independent deterministic governor may later activate a qualified manifest
  without owner review; discovery and enrichment themselves remain
  non-executable.
- Incomplete, paginated, exact-duplicate, over-broad, or conflicting source
  evidence fails closed and is never silently merged into an existing run.

## Consequences

- Discovery breadth can change daily without changing trading authority.
- The full raw snapshot consumes storage, but preserves source lineage and lets
  future ranking changes be replayed rather than rationalized after outcomes
  are known.
- A single-day liquidity prefilter is not an admission decision. It intentionally
  trades precision for a bounded second-stage workload.
- Planner health now proves the feature gate is enabled in production, while
  Paper submission and Live execution remain independently disabled there.
