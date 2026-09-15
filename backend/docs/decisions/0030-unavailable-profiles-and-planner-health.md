# ADR 0030 — Unavailable profiles and durable planner task health

Status: accepted by task07, including its corrected operational population rule.

## Failure and scope

A nominated symbol's reference endpoint returned HTTP 404. The enrichment loop
aborted before later candidates, then retried the same first nomination. Meanwhile
failure backoff emitted an ordinary IDLE report, causing false health recovery.
This is a data-availability and task-health repair, not looser strategy admission.

## Decisions

- A validated symbol/date-specific reference HTTP 404 becomes a separate immutable
  `PROFILE_UNAVAILABLE` disposition. Keep provider, endpoint, requested identity,
  actual HTTP status and observation time. Processing is terminal for that
  nomination/assessment identity; evidence remains incomplete, eligibility unknown
  (false means not admitted), execution authority false. Never manufacture profile
  or history payloads, call the symbol invalid, or turn missing evidence into a
  successful assessment. Other HTTP, transport, parsing and persistence failures
  remain failures. A new signal session may assess the symbol again.
- Continue the existing deterministic bounded batch only after committing that
  disposition. Every nomination needs a durable disposition before selection.
  Membership stays frozen once published; conflicting evidence fails closed.
- Preserve [ADR 0022](0022-dynamic-paper-research-universe.md): all reviewed core
  anchors plus up to the remaining dynamic capacity, maximum 100. Fewer qualified
  dynamic names alone is not a failure. Existing member-specific data/admission,
  ranking, capital, entry and protection gates remain unchanged.
- Retain legacy v1 selection meaning. A selection containing unavailable
  nominations uses attributable v2 coverage semantics: usable operational
  selection, completed processing, explicit incomplete nomination coverage and
  unavailable identities/counts. Its `complete` flag is false. Selection does not
  claim the later workflow's member-bar validation has already succeeded.
- Operational reports validate every actual frozen member, not an artificial
  100-member minimum. Exact 100 and full coverage remain prerequisites wherever
  [ADR 0025](0025-starvation-safe-paper-learning.md) requires them. Incomplete
  coverage cannot earn promotion/starvation completeness credit; undersized or
  coverage-incomplete selections skip nonqualifying Shadow work without blocking
  valid operational planning. Other research requirements remain unchanged.
- Persist planner task failure separately from liveness. Failure survives waiting,
  partial progress and process restart until verified usable completion; an old
  success cannot mask a failed current read/write. Completed output with missing
  nomination evidence remains an explicit coverage warning, never full recovery.
  Unrelated critical failures dominate. Preserve durable alert deduplication and
  recovery timing; do not rewrite historical incidents as healthy.

## Rollout and evidence

Migration 0031 adds separate unavailable evidence and planner state while retaining
existing immutable records. It is forward-only. A post-migration rollback needs a
retained runtime with readiness compatible with 0031, not database downgrade or
blind restoration of a runtime requiring 0030. The current handoff and verification
index hold deployment status and regression results; no forced order, new feed,
subscription, freshness tolerance or live-account authority is authorized.

Post-migration fallback is worker-only protective management with an audited durable
new-entry hold, verified broker protection and no unresolved working entry orders.
Planning, governance, API, advice and notification roles remain stopped; independent
host monitoring remains critical. Unknown schema or failed broker proof requires
reconciliation, not a declaration of recovery. Never downgrade evidence or silently
clear the hold to restore green status.
