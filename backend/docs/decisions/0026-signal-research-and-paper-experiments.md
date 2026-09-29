# ADR 0026: Signal-led research and owner-authorized Paper experiments

Accepted by the owner on 2026-09-08. This does not authorize Live execution or UI work.

> Note (2026-09-28): The UI requirements mentioned here are obsolete (UI removed 2026-09-28).

## Decision

- Signal opportunities come from complete, source-verified strategy evaluations,
  not Paper fills, holdings, portfolio allocation or a generated AI report.
  `/review/opportunities` is a bounded read-only conditional research list.
  Qualified-but-capacity-skipped setups remain eligible for this research list.
- Entry ranges and two-session validity are derived from the recorded strategy
  and canonical market sessions. Current prices and intraday invalidation are
  explicitly unchecked; an open time window is not proof the price is eligible.
  Expired, missing or inconsistent evidence is not represented as a current BUY.
- Paper lifecycle BUY/HOLD/SELL references describe only Paper positions/plans.
  They cannot claim actual real-account holdings or suitability. Research ideas
  use `real_account_action=NOT_ASSESSED`, never an automatic real-money BUY.
  Daily email can show conditional opportunities even when Paper advice is stale.
- Portfolio-aware real-account recommendations require actual account context
  in a later authorized phase. Live automation is a separate later decision;
  Paper promotions never propagate Live execution authority.

## Bounded Paper calibration

The owner explicitly approved `research-shallow-pullback-v1`: change only minimum
pullback from 3% to 2%, keeping maximum depth, confirmation, entry trigger/range,
stop logic, sizing, portfolio and execution safeguards unchanged. Preserve the
1.3.0 baseline and its immutable evidence.

Evidence motivating this experiment: the September 4 BAC evaluation failed only
the minimum-depth condition (approximately 2.5% pullback). This is evidence of an
additional testable setup, not evidence of positive returns. Existing plans also
failed to trigger, so the change does not guarantee trades or address every
reason for inactivity.

Migration 0029 adds `EXPERIMENTAL`, distinct from earned `PROMOTED`, to immutable
activation events. An explicit operator command binds owner approval, expected
baseline and parameters; its default is a write-free preflight. Actual activation
uses existing activation/portfolio locks and fresh, clear, flat switch checks.
No fabricated qualification/trial is inserted. The normal scheduler cannot invoke
this owner-only path. Runtime assessment, freeze and safe rollback still apply.
Retries are idempotent while this experiment is active; an ended experiment
cannot silently restart. Unsubmitted old-version plans are retired atomically.

Automatic Challenger promotion continues to require its existing evidence gates.
The research exception is permission to collect Paper evidence, not a weakening
of earned promotion or real-account standards.

## Verification and scope

Permanent tests cover broker-independent opportunity delivery, incomplete/tampered
source evidence, time windows, expiry, no real-account authority, and actual
PostgreSQL research preflight/activation/retry/freeze/rollback. Release status is
maintained only in the implementation handoff. UI requirements remain in task 04;
no UI or real-broker integration is part of this change.

The first real activation exposed two pre-existing release-wiring defects that
helper-level tests missed: the default planner repository/completion cadence
remained baseline-bound, and persistence derived a bootstrap UUID rather than
using the governor's stored non-baseline identity. The release gate therefore
requires an actual default-factory→workflow→PostgreSQL regression, with a baseline
cohort already present, research activation and accepted research-plan persistence.
Preserve immutable identities and evidence; fix the bindings, not the records.

The first real accepted research plan also requires the worker to consume the
producer's `selection_rank` field (integer 1–12, never bool), with the complete
producer→database→worker-context contract covered in that regression. The planner
must persist its actual two canonical activation sessions even when the cohort
already exists; opportunity windows cannot assume future calendar rows came from
daily-bar ingestion. Cold retries repair missing calendar evidence through the
normal provider path, not manual calendar invention or trading-evidence rewrites.
