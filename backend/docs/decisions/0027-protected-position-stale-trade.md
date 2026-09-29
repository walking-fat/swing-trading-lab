# ADR 0027: Bounded stale-trade admission for protected Paper holdings

- Status: Accepted for Paper following owner authorization and independent GO
- Date: 2026-09-11

## Context

The owner authorized a narrow execution-policy change after valid XOM protection
and current quotes could not clear the portfolio entry gate because the IEX last
trade was older than five seconds. This is separate from the repaired WFC
partial-fill parser defect. Missing evidence does not prove strategy conservatism,
profitability, or Challenger promotion eligibility.

## Decision

A holding may supply a distinct degraded protection assessment only in canonical
INITIAL_PROTECTION with a completed full entry, exact frozen fills, original stop,
and no pending actions, reductions, discrepancy or unresolved dispatch. Verify the
actual broker entry, protective orders, per-execution/cumulative fills and position;
summary flags alone are insufficient. Keep full account, cash, exposure, research,
event, reconciliation and candidate activation gates unchanged.

Keep normal exit observation validation, permitting only stale-market/last-trade
flags in this separate non-executable evidence type. Quotes remain valid, ordered,
no more than five seconds old and at most0.25% spread. The bid/ask and stale last
must lie strictly between the initial stop and first profit target. Last trade and
last complete durable exit observation must each be less than60seconds old at
submission. A fresh broker assessment, calendar, events and emergency state are
required. Mandatory event/time exits, triggered stops and working exit orders
continue blocking new exposure. Other lifecycle phases are ineligible.

The exception expires at the earliest of original quote+5seconds, collection
start+5seconds, trade+60seconds, last full exit observation+60seconds, slow-event
expiry, exchange close and day-ten15:45NewYork. The worker checks real time before
claim; both fresh activation and never-SENT recovery carry this deadline to the
pre-SENT and post-SENT dispatch checks. Expiry before SENT waits; after SENT it
quarantines without submitting or permitting a duplicate retry. Existing SENT
lookup and protective recovery retain their normal authority.

Degraded assessments journal verified broker facts only. They do not call the
exit state machine, trigger an exit, advance the durable full-observation timestamp,
or reset grace after a restart. Reports identify the affected symbols and the
PROTECTED_EXIT_TRADE_STALE condition; they must not be described as fully healthy.
Unknown or failed evidence retains portfolio-wide blocking. A full current exit
assessment must occur before another grace period can begin.

This release does not independently authorize time/event exits without their
existing required evidence. Separating those exit execution paths would require
its own implementation and review; an outstanding obligation never qualifies for
this exception.

## Validation and tradeoffs

PS-069 covers observed broker versus summary contradictions, invalid quantities,
cumulative histories, protection/status/order identities, missing events, day-ten
cutoff, price boundaries, stale/future data, slow claims and pre/post-SENT delays,
repeated degraded reads and restored immutable state. A real worker-to-entry
workflow test demonstrates that the deadline reaches submission. Full migrated
PostgreSQL regression and an actual-image GET-only canary precede deployment.

This can reduce unrelated entry blocking during a brief data gap. It knowingly
permits a new qualified Paper position while another holding's price-triggered
profit evaluation is temporarily unavailable, only within the bounded policy.
It does not count conditional eligibility as a fill or establish higher returns.

## Addendum (T12, 2026-09-28): dormant, kept on purpose

Since T2 (deployed with T7 on 2026-09-28), the worker prices a sparse or stale
last trade from the fresh quote midpoint, and gates orders on quote age alone.
The stale-last-trade condition this ADR admits (`PROTECTED_EXIT_TRADE_STALE`)
therefore no longer arises in normal operation; the path is dormant.

It stays for now, for three reasons:

- It is interleaved with the protected-exit supervisor, the capability report
  and entry admission (`worker.py`, `ProtectedExitAssessmentReport` and
  `_limited_capability_report`). Removing it changes trading-path execution
  policy, which needs its own scope and T2 review (authority.md rule 8), not a
  fix-forward item.
- It fails closed: unknown or failed evidence keeps portfolio-wide blocking, and
  expiry before SENT waits, after SENT quarantines.
- It stays visible. Its reason codes are in the host health `EXIT_DATA_REASONS`,
  so if it ever runs for more than 15 minutes during the session, it pages
  (`exit_data_unavailable`, T12), whether or not the cycle is stale-tagged.

Revisit when the exit/entry path is next rescoped. Remove it together with its
PS-069 tests, the capability-report branch and the reason codes.
