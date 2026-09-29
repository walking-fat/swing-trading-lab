# ADR 0007: Champion V1 Uses One Deterministic Trend-Pullback Strategy

- Status: Accepted

> Note (2026-09-28): Current release is 1.3.0 (`strategy/champion_v1/identity.py`). Exits are named per-plan policies (`strategy/exit_policy.py`): `fixed-10-v1` (legacy plans), `conditional-hold-v1` (new plans, hard max 15 sessions); `trailing-dead-money-v1` is design-only.

- Date: 2026-08-18

## Context

M1 requires one exact strategy before the low-level design and autonomous Alpaca
Paper vertical slice can begin. Earlier planning considered both trend pullbacks
and volume-confirmed breakouts, but combining them would mix distinct entry,
invalidation, timing, and execution behavior. The strategy also needs to remain
reproducible even when AI research output changes.

Massive Stocks Starter supplies sufficient end-of-day history but is delayed by
15 minutes, so it cannot be the activation source for a bounded intraday order.

## Decision

Use `champion_trend_pullback` version `1.0.0` as the only M1 Champion strategy.
It uses split-adjusted regular-session daily bars, a three-level market regime,
an exact 2–8-session and 3%–10% pullback definition, objective reversal
confirmation, next-two-session bounded entry, structure-plus-ATR invalidation,
and the accepted `+1.5R` partial-profit and fixed-ATR runner lifecycle.

Massive is authoritative for end-of-day signal features. Current execution-
venue trades and quotes activate intraday orders. LLM research can enrich or
veto a Trade Plan through policy but cannot create or rank Champion signals.

Volume-confirmed breakout logic is deferred to a separately versioned,
separately evaluated Challenger.

## Consequences

- M1 has one reproducible strategy and one broker-backed Paper portfolio.
- Signal quality can be separated from research, risk, and execution effects.
- Delayed market data cannot accidentally activate an intraday order.
- The initial opportunity set is intentionally smaller than a combined strategy.
- Breakouts and other hypotheses remain available without contaminating the
  Champion baseline.
- Any change to a signal threshold or exit rule creates a new StrategyVersion.

The complete normative rules are in
[`docs/07-champion-v1-strategy.md`](../07-champion-v1-strategy.md).
