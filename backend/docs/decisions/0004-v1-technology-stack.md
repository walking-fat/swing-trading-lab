# ADR 0004: V1 Technology Stack

- Status: Superseded in part by [owner-decisions](../../../docs/owner-decisions.md) (UI removed 2026-09-28)

> Note (2026-09-28): The Web/PWA/React UI parts no longer apply; FastAPI, PostgreSQL and Docker Compose still hold.

- Date: 2026-08-13

## Context

The owner is strongest in frontend development and wants a scalable but simple
private application. The workload is modest and does not justify a distributed
production platform.

## Decision

Use the smallest maintainable private Web/PWA that satisfies the implemented
owner workflows. Prefer React and TypeScript when their component and type
models materially reduce maintenance; treat Next.js and SSR/Server Components
as optional implementation choices, not product requirements. Use FastAPI and
Python for APIs and independent workers; PostgreSQL with JSONB for operational
and raw recent data; Parquet for larger historical analytics; and Docker
Compose on AWS Lightsail.

Do not add Redis, a vector database, Kubernetes, Spring Boot, Go, Rust, Kotlin,
or native iOS in V1 without measured need.

## Consequences

- The UI may use the owner's familiar React/TypeScript stack, but avoids a
  framework runtime unless the workflow, authentication, or rendering needs
  justify it.
- Python keeps data, research, and brokerage integrations straightforward.
- PostgreSQL initially handles durable job coordination and the outbox.
- A modular-monolith discipline is required to avoid accidental coupling.
