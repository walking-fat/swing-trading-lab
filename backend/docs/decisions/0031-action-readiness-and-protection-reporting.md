# ADR 0031: Separate execution readiness from protection observations

- Status: Accepted; Paper worker deployed September21, 2026 after independent reviews
- Date: 2026-09-21
- Scope: Paper reporting and mandatory-exit detection, not expanded execution authority

## Decision and action matrix

Service liveness, account/order/protection reconciliation, and per-action market
readiness are independent dimensions. A stale qualifying trade is not proof that
the process stopped or that a verified broker stop disappeared. It does prevent
claiming complete trade-triggered strategy evaluation.

| Evidence/state | Protection reporting | Trade-triggered actions | New entry | Mandatory exit |
|---|---|---|---|---|
| Complete fresh strategy and broker evidence | Verified at observation | Existing rules | Existing gates | Existing execution route |
| Exact existing ADR0027 admission | Existing bounded degraded proof | Still unavailable on stale trade | Original five-second/60-second deadline only | Due obligation excludes admission |
| Fresh broker/event/calendar, exact stop/position, stale or missing quote/trade evidence or old last-FULL outside ADR0027 | PROTECTED_DATA_LIMITED, as-of only; refined source path pending acceptance | Unavailable; observation gap explicit | Blocked | Independently detect before market rejection |
| Runner protected but trade-trigger evidence incomplete | PROTECTED_DATA_LIMITED only after exact runner identity/quantity/stop validation | Target/runner evaluation unavailable | Blocked | Independently detect |
| Quote crosses a stop/target or evidence misses an interval | Never infer that no crossing occurred | No quote substitution for trade triggers | Existing gates, no new permission | Unresolved protective trigger is critical |
| Emergency, event exit or time exit due with insufficient authorized dispatch evidence | EXIT_REQUIRED_BLOCKED; not protected-only | No new stale-data dispatch branch | Blocked | Named obligation remains critical |
| Unknown events/calendar, pending/conflicting actions, protection mismatch, trigger/fill/cancel/replacement contradiction | UNKNOWN or critical, never limited success | Existing fail-closed behavior | Blocked | Unknown is not no obligation |
| Fully closed/zero position | No invented protection requirement | Existing terminal behavior | Existing portfolio gates | No invented sell obligation |

The 60-second last-FULL age remains a loss-of-complete-trade-observation measure
and an ADR0027 admission boundary. Protection observations never change that
timestamp, renew any five-second executable proof, or bypass portfolio blocking.
The old ADR0027 branch is neither broadened nor revoked.

## Reporting proof

### September 22 refinement — broker observations independent of price readiness

The refinement is source work pending release acceptance; it does not change
action-time execution gates. `BrokerProtectionFacts` contains no price and no
executable `ExitObservation`. It records the original broker snapshot time and
requires a coherent collection within five seconds on both wall and monotonic
clocks, a current broker clock, exact positions/fills/orders, and known calendar
and event evidence. Quote/trade source age is a separate concern: stale or missing
prices may leave a reporting-only order-presence observation, not action authority.
Known stop-crossing evidence, triggered/partially filled or pending orders,
quantity/identity contradictions, missing protection, unknown events/calendar,
and unclear reconciliation cannot be hidden by that observation.

The two-minute reporting ceiling starts at the original broker collection time,
not cycle completion, polling, display, or restart. Every holding must still pass
the same-cycle final reconciliation/journal check. A completed full price
observation may follow its earlier broker snapshot; neither timestamp is restamped.
The five-second quote/trade action gates and legacy ADR0027 admission stay unchanged.
Order presence does not establish that prices never crossed a stop, that a stop
will fill, adequate liquidity, or continuing protection after the observation.

Mandatory time exits are detected from the verified calendar even if a delayed
market request crosses the day-ten cutoff at the same moment an event cache expires.
This detects an obligation only: unknown event evidence stays blocking and no
stale-data dispatch is added.

Existing diagnostics distinguish source quote/trade ages, request elapsed time,
collection elapsed time, and worker phase timing. September 22 failure-path samples
showed subsecond collection with quote ages above five seconds; they are not an
unbiased distribution of all quotes. No new timer, provider, or age threshold is
introduced to make status appear healthy.

An additive versioned capability assessment is separate from all admission inputs.
It identifies each nonzero holding, its protection verification time, exact coverage,
last full strategy observation, missed observation interval, and unavailable actions.
Classification time is actual cycle completion; reporting validity cannot exceed
the existing two-minute heartbeat evidence window. This is a report about the
completed cycle, not standing execution authority or proof of future protection.

Every nonzero holding needs proof from that same cycle. Reconcile exact positions
and order identities against current known evidence; newer conflicting state,
partial coverage, missing proof or a failed cycle cannot borrow an earlier healthy
holding observation. Historical observations may remain visible with their ages.
Host parsing validates types, fixed enums, uniqueness, coverage and time bounds.
Critical wins across overlapping cycles; existing five-minute recovery rules stay.
Earlier valid noncritical limitations do not make a newest independently valid FULL
or legacy limited cycle critical. Historical reporting proof is evaluated at its
original classification time and is never reused as current holding protection.
Alert/recovery text names the affected/recovered capability and observation period.

## Confirmed mandatory-detection defect and bounded repair

Current provider assembly rejects stale quotes before building the exit observation;
stale trades reach only the narrow INITIAL_PROTECTION degradation branch. The
exit domain also rejects market staleness before emergency/event/time predicates.
Consequently a real obligation may appear only as a generic missing-data failure.

Detect independently from verified emergency, calendar, event and holding-day facts
before market-data rejection. Preserve exchange/session/timezone and original
deadlines, pending orders, quantity and terminal/zero-position semantics. If market
evidence is insufficient for the existing dispatch route, report EXIT_REQUIRED_BLOCKED.
Do not fake market freshness or generate stale-market commands. Such dispatch
would require its own explicit typed authority and separate review.

## Required acceptance

Regressions cover missed targets, stop-crossing uncertainty, runner state, old quote
with emergency/event/day-ten obligation, unknown/future event/calendar evidence,
mandatory obligation despite a verified stop, later protection contradiction,
multi-holding six-to-eight-second cycles, expired heartbeat, and unchanged last-FULL
and executable deadlines. Legacy ADR0027 valid admission must behave identically;
expired/invalid admission and new reporting-only limited cases must remain blocked.
Host-first deployment requires full regression and two consecutive source reviews.

Position snapshot hashes retain the original checkpoint quantity strings. The
reader compares their finite, nonnegative Decimal values against SQL quantities
and expected positions, then verifies the original serialized hash. SQL numeric
scale changes do not redefine an immutable evidence commitment.
