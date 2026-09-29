# ADR 0012: Champion 1.1 deterministic broad-universe admission

## Status

Accepted

> Note (2026-09-28): Release 1.1.0 is legacy; the current Champion release is 1.3.0.

## Context

Champion `1.0.0` was validated on a six-ETF integration canary. Activating a
54-symbol stock-heavy Core Universe changes the evidence population and adds
admission facts that were not part of the old evaluation identity. Reusing the
old strategy-version key would either mix populations or conflict with the
immutable evaluations already stored for the same market session.

## Decision

- Activate `champion_trend_pullback` version `1.1.0` for the versioned
  `core-tech-supply-chain-v1` manifest.
- Require 252 complete sessions, a latest close of at least USD 10, and at least
  USD 50 million of 20-session median daily dollar volume before setup
  evaluation.
- Keep setup, entry, sizing, and exit calculations unchanged and pinned to the
  latest canonical 210-session window.
- Store the universe version and admission facts in every feature and decision
  snapshot. Keep `1.0.0` records immutable as historical canary evidence.
- Continue to enforce fresh instrument classification, spread, event, broker,
  and reconciliation checks at activation. A manifest entry is not itself
  permission to trade.

## Consequences

Broad-universe evidence cannot silently collide with or rewrite the canary
history. Comparisons across `1.0.0` and `1.1.0` must account for the changed
population. LLM analysis may explain those cohorts but cannot relax admission
or promote the version.
