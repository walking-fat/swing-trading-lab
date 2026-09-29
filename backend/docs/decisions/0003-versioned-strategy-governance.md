# ADR 0003: Versioned Strategy Governance

- Status: Superseded in part by ADR 0021
- Date: 2026-08-13

## Context

Allowing an LLM to modify production strategy after a few wins or losses would
invite overfitting, hidden regime assumptions, and irreproducible decisions.
Using a fixed foundation model does not require copying a single public trading
strategy; proprietary value can reside in data selection, features, rules,
evaluation, and execution discipline.

## Decision

The active Champion is immutable by version. Research and evaluations may
propose a separately versioned Challenger. Promotion requires predefined
evidence, comparison, and explicit owner approval. The LLM does not directly
write or promote production strategy parameters.

## Consequences

- Every historical decision remains reproducible.
- Strategy evolution is slower but measurable.
- Champion, Challenger, and experimental lab capital/performance are isolated.
- Strategy review tooling is a first-class product feature.
