# ADR 0011: Multi-candidate Paper evidence pool with bounded execution slots

## Status

Superseded in part by ADR 0022

## Context

The six-ETF, one-plan deployment was an integration canary. It proves that the
planner, Paper executor, reconciliation, advisor, and cloud controls compose,
but it is too narrow to build the cross-sectional evidence needed by a useful
stock advisor. A large Paper cash balance is not itself permission to create
more exposure. Candidate breadth and portfolio concurrency are separate
decisions.

The future advisor needs to know not only which setup was traded, but which
other setups were eligible, why they ranked lower, and what happened after they
were skipped. Otherwise it cannot distinguish strategy quality from selection
and capacity effects.

## Decision

- Build a broad, versioned daily candidate pool. Every evaluated symbol is
  retained as `REJECTED`, `CAPACITY_SKIPPED`, or `ACCEPTED`, with its complete
  deterministic snapshot and rank inputs.
- Treat `CAPACITY_SKIPPED` as a positive mechanical setup that was not assigned
  an executable slot. Track its subsequent outcome as shadow evidence without
  creating a broker order.
- Expand from the six-ETF canary toward the already accepted 50–80 instrument
  Core Universe only through explicit admission rules for instrument type,
  history completeness, liquidity, price, spread, events, and data quality.
- The first deployed breadth manifest is
  `config/core-universe-tech-v1.json`: 54 reviewed symbols, approximately 70%
  core technology including technology ETFs and 30% supply-chain or adjacent
  infrastructure. Each evaluation binds `core-tech-supply-chain-v1` in its
  immutable feature snapshot. Daily admission requires 252 complete sessions,
  a latest close of at least USD 10, and at least USD 50 million of 20-session
  median daily dollar volume. Spread, instrument classification, event, and
  broker facts remain mandatory fresh pre-entry gates rather than stale
  manifest assertions.
- Keep LLM prose and scores outside candidate admission, deterministic ranking,
  sizing, and execution. The advisor may compare accepted, rejected, traded,
  and shadow outcomes, but cannot promote a candidate or strategy.
- Stage Paper concurrency rather than removing the single-position invariant in
  place. The first multi-position execution policy allows at most three
  active or pending Champion positions, while retaining the existing maximum
  risk of 0.25% of equity and maximum notional of 10% of equity per position.
  It will also enforce portfolio ceilings of 0.75% planned open risk and 30% gross
  notional, then apply stricter cash, sector, overlap, correlation, liquidity,
  event, and broker constraints.
- The three-slot implementation is governed by ADR 0014. Claiming, correlated
  checkpointing, idempotent recovery, protection, multi-position
  reconciliation, exit ordering, and restart behavior remain release gates.
- Evidence-backed real-account recommendations remain owner-reviewed and
  manually executed. Paper capacity does not translate into Live authority or
  position sizing.

## Consequences

- The system can begin learning from more than the one candidate that receives
  a Paper slot, reducing winner-only and execution-only selection bias.
- A broad pool may contain highly correlated securities. Symbol count is not a
  diversification measure; overlap and portfolio exposure must be measured.
- More candidates increase provider calls. Massive reads therefore have bounded
  rate-limit and transient-failure retry before the manifest is activated on
  the cloud host; completeness remains fail closed and operational telemetry is
  retained.
- Multi-position Paper execution is an execution-policy change with migration
  and recovery risk, not a configuration toggle.
