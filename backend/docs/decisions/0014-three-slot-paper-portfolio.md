# ADR 0014: Three-slot Champion Paper portfolio

- Status: Superseded (capacity/sizing) by ADR 0022 and T5 sizing `champion-paper-research-15-v2` ([risk policy](../02-trading-and-risk-policy.md))

> Note (2026-09-28): Now 15 slots, 0.5% risk, 15% notional, 6% portfolio risk (`portfolio_policy.py`); the journal/broker commitment rules still apply.

- Date: 2026-09-03

## Context

The broad 54-symbol evidence pool and immutable shadow outcomes are operating,
but the broker-backed executor still admitted only one plan at a time. That
single-position canary cannot exercise portfolio selection, simultaneous
protection, or multi-position recovery. Simply deleting the old guard would be
unsafe because a netted Alpaca Paper account can contain positions and orders
whose ownership must be proven before any additional risk is created.

## Decision

Activate versioned policy `champion-paper-3slot-v1` for the broker-backed
Champion portfolio.

- The deterministic daily planner may publish at most three plans from one
  signal-session cohort. Ranking remains deterministic; the LLM cannot admit,
  size, rank, or claim a candidate.
- Each position keeps the existing 0.25% planned-risk and 10% notional caps.
  The portfolio additionally caps planned risk at 0.75% of current equity and
  gross planned notional at 30%. Cash and non-marginable buying power must cover
  the candidate at claim time.
- At most two selected plans may share a manifest bucket, at most one may be a
  technology ETF, and pairwise 60-return correlation must be available and no
  greater than 0.85.
- A new claim is permitted only after every active plan has a hash-verified
  immutable exit snapshot with a fresh broker-position observation. Broker
  positions must exactly match those commitments, and every open broker order
  must exactly match an immutable journal-owned semantic identity.
- Portfolio commitment, known-open-order, terminal-recent-order, and current
  broker semantic hashes are stored in the checkpoint and recomputed under one
  portfolio advisory lock immediately before claim. Exit-journal mutations use
  the same lock. A mismatch, incomplete page, unknown position/order, stale
  checkpoint, or risk breach fails closed.
- The first release allows additional positions only from the same signal
  session as an already active position. Carrying a position into a later
  session therefore blocks a new cohort. Relaxing cohort overlap requires a new
  policy version with explicit cross-cohort exposure tests.
- Migration `0015_three_slot_policy` cancels unsubmitted plans lacking the new
  policy binding, updates the exact Champion portfolio metadata, and adds the
  checkpoint evidence columns. It does not modify active broker work.

## Consequences

- Up to three independently protected Champion positions can accumulate real
  Paper execution evidence while every other candidate continues to accumulate
  shadow outcomes.
- Throughput is intentionally staged: a second claim waits until the first
  position and protection are observed and journal-reconciled. Safety takes
  precedence over filling all slots in one worker pass.
- A valid preexisting position or protective order is no longer treated as an
  automatic error; it is allowed only when exact broker and journal semantics
  agree. Unknown or changed semantics still block all new risk.
- This policy changes Paper experimentation only. Real-account guidance remains
  owner-reviewed and every real order remains manually placed.
