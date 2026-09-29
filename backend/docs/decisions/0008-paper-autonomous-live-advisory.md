# ADR 0008: Autonomous Paper, advisory-only Live

## Status

Accepted

> Note (2026-09-28): Roadmap in [owner-decisions](../../../docs/owner-decisions.md): main account read-only + manual (T10); autonomous Agentic only behind the T11 gates, which requires the new decision this ADR calls for.

Supersedes the Live-execution portion of ADR 0002. Its autonomous Paper decision
remains in force.

## Context

Alpaca Paper is the sandbox for validating strategy behavior, execution safety,
and operational evidence. The owner wants the system to operate and monitor that
sandbox automatically, then review its plans and results. Real-account decisions
have a materially different authority boundary.

## Decision

- Alpaca Paper may become autonomous only after its documented gates and
  regression scenarios pass.
- The real broker account remains advisory-only: the system may generate a plan,
  rationale, and monitoring report, but the owner manually decides and places
  every buy, sell, or hold action.
- Release 1.x does not connect to a real broker or ingest real-account holdings.
  Its owner recommendations are deterministic projections of reconciled Paper
  evidence, and every displayed Paper quantity is reference-only.
- Paper activation, profitability, or elapsed test time cannot enable Live order
  submission.
- Real-holdings access, real-broker connectivity, and any Live automation are
  deferred to 2.0 or later. Each requires a new accepted decision, separately
  tested broker capabilities, new safety gates, and explicit implementation; it
  is not an implicit continuation of this milestone.

## Consequences

- Paper defects remain urgent when they can invalidate experiment evidence or
  teach unsafe operational behavior, even though no real funds are at risk.
- Paper results inform a future real-account plan but do not constitute an order
  or authorization.
- The current code continues to reject `LIVE_EXECUTION_ENABLED=true` and contains
  no Live submission path.
