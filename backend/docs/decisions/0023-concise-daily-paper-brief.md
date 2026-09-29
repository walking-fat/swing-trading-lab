# ADR 0023: Concise daily Paper brief over complete private evidence

## Status

Superseded in part by [owner-decisions](../../../docs/owner-decisions.md) (Email)

> Note (2026-09-28): The brief is never emailed (`DAILY_BRIEF` and `DAILY_BRIEF_ACTIONABLE` are OFF in `notification_policy.py`); its evidence and prompt rules remain.

## Context

Prompt V7 supplied all 100 current-session evaluation diagnostics to the daily
language-model report and required one prose note per symbol. A representative
run used 65,173 input and 10,576 output tokens, while the owner-facing email was
mostly a restatement of deterministic audit evidence. The immutable database is
the correct home for complete candidate detail; email should communicate current
decisions, plan boundaries, material risk, and the next automated action.

## Decision

- Preserve every evaluation and diagnostic in append-only PostgreSQL evidence.
- Give prompt V8 the complete population count, status counts, rejection-reason
  aggregation, and a content hash of the full population.
- Include detailed prose evidence only for every accepted candidate, the first
  six capacity-skipped candidates, and the six rejected candidates with the
  fewest deterministic rejection reasons. The selection is deterministic and
  its complete focus set must be covered exactly by structured output.
- Bound completed-trade detail to the five most recent records while retaining
  deterministic lifetime performance aggregates.
- Route the daily brief through `gpt-5.6-terra` with an 8,000-output-token safety
  ceiling. Strategy hypotheses and candidate research remain on
  `gpt-5.6-sol` with their separate 24,000-token contract.
- Render email as a one-screen decision brief: today's decision, actionable
  plans/watchlist, at most two strategy signals, at most two material blockers,
  and at most two next automated actions. Individual rejected candidates and
  routine completeness statements stay out of email; data-quality notes appear
  only when they contain a potential error, gap, mismatch, missing/stale data,
  or another unavailable input. Empty sections are omitted.
- Keep API usage in a compact footer for cost observability. Neither output
  safety ceiling is a monthly spending cap.

## Consequences

Normal daily reports become materially cheaper and easier to scan without
deleting evidence or changing any deterministic signal, sizing, Paper execution,
or strategy-promotion rule. Full candidate reconstruction remains available from
PostgreSQL and the local-only API. Prompt V8 supersedes ADR 0019 only for how much
detail is sent to daily prose generation; ADR 0019 remains authoritative for the
complete stored diagnostic ledger.
