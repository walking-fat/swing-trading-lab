# ADR 0010: Cloud evidence loop and advisory-only real-account guidance

## Status

Superseded in part by ADR 0021

## Context

Autonomous Paper execution is necessary but is not the product's final purpose.
The owner wants a private stock advisor whose real-account guidance is supported
by longitudinal Paper strategy and execution evidence. A local laptop cannot be
a required scheduler or analysis dependency because it may be offline.

## Decision

- AWS Lightsail is the authoritative always-on runtime and PostgreSQL is the
  operational system of record.
- A read-only market-data planner and a separately authorized Paper executor run
  as independent processes. The planner can publish immutable plans but cannot
  submit orders; the executor cannot invent or modify strategy rules.
- Ingestion, planning, Paper execution, reconciliation, evaluation, research,
  reporting, health checks, and notification production run in the cloud.
- Local tools consume logs and stored reports, develop and test changes, and
  deploy reviewed immutable versions. They are not part of the daily runtime.
- AI output is untrusted structured research and analysis. It has no broker tool,
  cannot set prices or sizing, and cannot promote or deploy a strategy.
- Automated iteration may propose and evaluate isolated Challengers. ADR 0021
  supersedes the owner-review requirement for Paper promotion with an
  independent deterministic governor; the LLM still cannot promote itself.
- The real account is advisory-only. The system may generate an evidence-backed
  buy, sell, hold, or monitoring artifact; the owner manually decides and acts.
- Live order submission remains absent and `LIVE_EXECUTION_ENABLED=true` remains
  rejected.

## Consequences

- Paper samples must be accumulated and reported over time before strategy
  quality claims or real-account guidance are justified.
- Cloud scheduling, monitoring, backups, notification delivery, and rollback are
  release requirements rather than optional deployment polish.
- A failure of research or reporting cannot silently widen execution authority.
- The product may become increasingly useful as an advisor without ever gaining
  authority to submit a real-money order.
