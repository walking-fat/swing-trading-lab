# ADR 0006: Paper Portfolio Isolation

- Status: Accepted
- Date: 2026-08-13

## Context

Champion, Broad Market Challenger, and Biotech Event Lab need independent cash,
positions, orders, and performance. A single broker account nets positions by
instrument. Merely tagging local records cannot prevent strategies from sharing
or closing each other's broker position.

## Decision

Use Alpaca Paper as the broker-backed execution venue for Champion in the first
vertical slice. Use deterministic, independently funded internal simulation
ledgers for Challenger and Lab portfolios unless Alpaca provides separately
credentialed paper accounts that preserve real isolation.

Record execution mode and fill-model version with every Paper order and result.

## Consequences

- Champion validates the external broker integration and Paper/Live calibration.
- Challenger and Lab strategies can run concurrently without position netting.
- Internal simulation requires explicit spread, slippage, partial-fill,
  settlement, and corporate-action rules.
- Results from different execution modes must be reported separately before any
  strategy comparison.
