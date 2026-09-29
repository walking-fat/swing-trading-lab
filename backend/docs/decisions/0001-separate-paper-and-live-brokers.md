# ADR 0001: Separate Paper and Live Brokers

- Status: Accepted

> Note (2026-09-28): Main Robinhood is read-only monitoring plus manual execution (T10); a separate Robinhood Agentic account (a small fixed amount) may trade autonomously only after the T11 gates in [owner-decisions](../../../docs/owner-decisions.md).

- Date: 2026-08-13

## Context

Alpaca provides a strong Paper Trading API and a natural automated-agent flow.
The owner prefers Robinhood's dedicated Cash-account experience for initial
Live learning and values broker-level prevention of borrowing. The strategy is
swing trading rather than high-frequency execution, so small broker-simulation
differences are acceptable if measured.

## Decision

Use Alpaca Paper for autonomous Paper execution and Robinhood Agentic Cash for
the dedicated Live account. Broker adapters expose a normalized internal model,
while raw capabilities and observations remain broker-specific.

## Consequences

- Paper and Live execution will not be perfectly identical.
- The system must calibrate fills, order types, fractional-share behavior,
  settlement, and slippage instead of assuming equivalence.
- Broker-side order features must be capability-tested individually.
- Moving Live to Alpaca later remains possible if account scale, position count,
  or desired automation justifies it.
