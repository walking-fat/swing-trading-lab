# ADR 0029: Distinguish accepted protection degradation from critical failure

- Status: Superseded in part by T2 (2026-09-27) and T12 (2026-09-28) ([HISTORY](../../../docs/upgrade/HISTORY.md))

> Note (2026-09-28): No degraded (P2) mail is sent. Any missing required exit data, including `PROTECTED_DATA_LIMITED`, stale or not, sustained over 15 min in the regular session is critical and pages (`backend/scripts/cloud_healthcheck.py` `_exit_data_unavailable`).
>
> Note (2026-09-30, measurement refined; confirmed 2026-10-01, the owner delegated the decision to the coordination session): "sustained" is measured per held symbol. The rule pages only when the **same** symbol's required exit data was unavailable in every classified worker cycle for > 15 min, plus the cycle before (`_exit_data_unavailable_sustained`). Per-symbol evidence comes from EXIT stale skips, capability holdings with `missing_observation_since`, and the worker's own symbol for each DATA_LIMITED / DEGRADED exit (`data_limited_exit_symbols`, `degraded_exit_symbols`). A cycle that loses exit data without naming a symbol counts against every held symbol; so does a cycle whose DATA_LIMITED / DEGRADED exits are not each named by the worker (identity, not a count: a symbol named only elsewhere cannot stand in). Brief staleness that rotates across symbols (each < ~140 s) no longer pages. Failed-closed cycles (e.g. `WORKER_CYCLE_FAILED`) are neutral: they neither break a run nor extend or prove one, and the page is decided from the newest classified cycle, so a failure cannot hide it. An all-failed worker is paged by liveness instead. The intent (missing required exit data > 15 min in session pages) is unchanged; the old measurement also paged when different symbols were stale in turn.

- Date: 2026-09-14
- Authority: Owner-authorized task07 decision; task03 implements, task08 coordinates maintenance

## Decision

Keep ADR0027 execution policy, all freshness/deadline checks, sizing and dispatch
authority unchanged. A fresh quote is not a fresh trade. Reporting never renews
the original trade or last-full-observation budget and cannot authorize an exit.

The worker emits a minimal versioned protection-assessment proof only after the
existing bounded validation and broker journaling succeed for a stable exit
batch. Completed-cycle output retains the original earliest expiry; an expired
or backward completion clock removes the proof. The host requires exact proof,
symbol/status/count consistency and an otherwise normal terminal outcome. An
incidental diagnostic or stale-trade reason alone is insufficient.

The independent host preserves process/heartbeat checks and the legacy
`worker_execution_health` full-readiness boolean. It reports `healthy`,
`degraded`, or `unhealthy`; accepted-only degradation keeps full readiness false
and carries affected symbols, an as-of timestamp and explicit limitations. All
completed cycles in the overlapping two-minute window count; critical wins.
Missing/malformed evidence, expired/rejected grace, stale/wide quotes, protection
loss, mandatory-action blocks, authority drift and infrastructure failures remain
critical. Normal idle/no-pending-plan and verified closed sessions are not failures.

Accepted-only degradation produces a transition-deduplicated P2, not full recovery.
Critical remains immediate P1. Critical-to-degraded needs five minutes of
gap-aware noncritical observations; full recovery independently needs five minutes
of full-current observations. Degraded samples cannot advance that full-recovery
clock. SMTP failure must retain retryable incident state, never acknowledge an
unsent transition. Explicit warning is a successful monitor execution, not a
systemd process failure; critical incidents and notification failures exit nonzero.

## Release boundary

Deploy compatible host scripts before the worker. Preserve the previous host
scripts, alert state and images for coordinated rollback; do not feed new degraded
state blindly into an old two-state consumer. Never erase unresolved incidents
or restore a stale recovery clock to claim health. Verify the actual image
entrypoint, required PostgreSQL regression, two sequential independent GO reviews
and live Paper protection using GET-only reads. No forced orders or new schema.

One bounded attribution pass uses existing ADR0028 diagnostics first. Latest
snapshot event ages do not establish why a qualifying trade is absent. On
September14 task08 observed both accepted degradation and actual stale-quote/
expired-grace failures; endpoint/condition causes remain unresolved. No extra
collector or data calls are necessary for this reporting correction.

## Separately approved follow-ons

Next: a non-executing paired pre-fill cancellation-floor experiment, with the
unchanged stop as the alternative floor, separate accounting and fifteen frozen
expected sessions (missing evidence remains incomplete). Then additive
deterministic stored-data summaries of population/funnel, candidate reasons,
execution-date activity, versioned performance and research evidence. No new
external calls, LLM budget, cadence, executable strategy/risk changes or UI work
are included. Those features need their own implementation and acceptance, not
implicit inclusion in this release.
