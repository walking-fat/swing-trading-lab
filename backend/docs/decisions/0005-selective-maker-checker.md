# ADR 0005: Selective Maker–Checker Review

- Status: Accepted
- Date: 2026-08-13

## Context

A continuous two-agent implementation loop would add time and token cost to a
small private project. However, subtle mistakes in execution, risk, and
authorization code can create disproportionate financial harm.

## Decision

Use independent Maker–Checker review only for high-risk boundaries: sizing,
approval, broker state machines, idempotency, protective exits,
reconciliation, credentials, and authorization. Use ordinary implementation and
tests for routine UI, reporting, and low-risk CRUD.

## Consequences

- Review effort is concentrated where failure cost is highest.
- High-risk changes need explicit invariants, tests, and review evidence.
- Not every pull request or generated file requires a second-agent loop.
