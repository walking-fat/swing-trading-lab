# ADR 0024: Alpha Vantage earnings calendar boundary

- Status: Accepted
- Date: 2026-09-04
- Supersedes: Massive TMX Corporate Events as the production earnings source

## Context

The Paper entry and exit gates require known near-term earnings dates. Massive
reference data is available under the current account, but its TMX Corporate
Events endpoint is a separately priced dataset and returns HTTP 403. Treating
that 403 as unknown risk correctly blocked common-stock entries, but repeatedly
calling an unauthorized endpoint cannot become a working production design.

## Decision

- Massive remains the source for adjusted bars and instrument classification.
- Alpha Vantage `EARNINGS_CALENDAR` supplies the common-stock earnings calendar.
  The worker downloads the complete three-month CSV, validates every row, and
  filters symbols and date windows locally.
- A factory-owned 12-hour cache survives the worker's short-lived provider
  clients. This bounds normal use to at most two calendar requests per day and
  stays below the current free-account daily limit.
- Missing credentials, HTTP failures, JSON/rate-limit messages, incomplete CSV
  headers, invalid rows, stale evidence, or symbol mismatches fail closed.
- ETFs continue to bypass company earnings only after Massive confirms the
  instrument is an active US ETF.
- The Alpha Vantage key exists separately in each environment's ignored,
  mode-600 environment file. Only the Paper worker receives it.
- OpenAI may explain public-event evidence but is not the deterministic source
  for an automated entry or mandatory exit gate.

## Consequences

No paid TMX subscription is required for the current candidate scale. Entry and
mandatory pre-earnings exit use the same calendar source, and worker restarts do
not consume one free request per polling cycle. A future provider replacement
must preserve completeness, caching, attribution, and fail-closed behavior.
