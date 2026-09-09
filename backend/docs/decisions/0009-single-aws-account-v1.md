# ADR 0009: Single AWS account for V1

## Status

Accepted

## Context

V1 is a private, single-owner system. Its planned cloud footprint is one
Lightsail host running a modular monolith, workers, and PostgreSQL through
Docker Compose. Alpaca Paper is the only autonomous execution environment, and
all real-account trading remains manual. There is no V1 team, tenant, regulated
workload, or separately operated production estate that requires account-level
isolation.

Enabling AWS Organizations or an organization instance of IAM Identity Center
can change new-account plan and credit eligibility. Identity setup must therefore
follow the accepted workload architecture instead of introducing multi-account
infrastructure preemptively.

## Decision

- V1 requires one AWS account only.
- AWS Organizations, Control Tower, and additional AWS accounts are not V1
  dependencies.
- Local development and Alpaca Paper validation remain outside AWS until the
  M3/M4 deployment decision.
- A single-account deployment uses root MFA plus a distinct MFA-protected daily
  administrative identity. Long-lived access keys are not created for a human
  administrator.
- An existing organization may remain, but the application must not depend on
  organization-only services or multi-account permission sets.
- Reconsider multi-account architecture only when a concrete trigger exists:
  multiple human operators, separately owned workloads, a production blast-
  radius requirement that cannot be met within one account, or compliance and
  audit requirements.

## Consequences

- V1 keeps the documented single-server, low-cost deployment posture.
- Multi-account governance cannot be cited as a prerequisite for Paper testing
  or initial deployment.
- Before any future account-plan, Organizations, Control Tower, or Identity
  Center choice, current billing and credit consequences must be reviewed and
  recorded before the owner acts.
- A future multi-account requirement supersedes this ADR through a new decision;
  it is not inferred from normal application growth.
