# Domain Model

> Accounts, purpose and authority: see [owner decisions](../../docs/owner-decisions.md) (single source).

This document defines conceptual entities and invariants. Physical PostgreSQL
tables and migrations will be specified in the low-level design.

## 1. Core entities

| Entity | Purpose | Important fields |
| --- | --- | --- |
| Instrument | Canonical tradable/security identity | symbol, asset type, exchange, currency, status |
| UniverseMembership | Time-bounded membership and mandate | universe, instrument, effective dates, reason, review status |
| MarketObservation | Normalized price/volume/quote fact | instrument, observed_at, provider, values, quality |
| SourceDocument | Filing, news, trial, FDA, or event source | source URI, published_at, retrieved_at, hash, lineage |
| Event | Earnings or material market/corporate event | type, scheduled_at, confidence, status, sources |
| ResearchPacket | Structured evidence snapshot | schema version, as_of, claims, counterclaims, gaps, cost |
| StrategyVersion | Immutable decision logic identity | strategy, semantic version, parameters, code hash, status |
| Signal | Strategy output before portfolio/risk policy | instrument, strategy version, as_of, score, horizon |
| TradePlan | Bounded proposal and lifecycle | portfolio, entry, invalidation, exits, risk, expiry, evidence |
| Approval | Owner authorization decision | plan revision, scope, decided_at, expires_at, result |
| Portfolio | Champion, Challenger, Lab, or Live mandate | environment, broker, policy version, capital model |
| PositionLot | Expected or observed filled inventory | portfolio, instrument, quantity, cost, source, timestamps |
| OrderIntent | Internal desired broker side effect | plan, purpose, limits, state, idempotency key |
| BrokerOrder | Broker-observed order | broker ID, status, quantity, prices, raw snapshot |
| Fill | Broker-observed execution | broker order, quantity, price, executed_at |
| CashLedger | Settled, unsettled, reserved, and observed cash | portfolio, category, amount, effective_at |
| ReconciliationRun | Comparison of local and broker state | started_at, result, discrepancies, actions |
| EvaluationSnapshot | Point-in-time outcome and attribution | plan/signal, horizon, marks, R, costs, cohort |
| Notification | Routed owner communication | priority, subject, expires_at, channel, delivery state |
| JobRun | Durable background execution | job type, input hash, lease, attempts, status, cost |
| AuditEvent | Append-only control history | actor, action, entity, before/after references, time |

## 2. Portfolio identities

- `LIVE`: real-account identity. The main Robinhood account is read-only
  (T10, not built) with manual execution forever; the Robinhood Agentic account
  (a small fixed amount) is autonomous only after the T11 gates hold.
- `CHAMPION_PAPER`: formal Alpaca Paper Twin of Live-compatible strategy
- `BROAD_MARKET_CHALLENGER`: cross-sector Paper experiment
- `BIOTECH_EVENT_LAB`: Paper-only catalyst experiment
- `MARKET_SENSORS`: non-portfolio analytical context

The physical broker account and the analytical portfolio are separate concepts,
but a single netted brokerage account cannot provide independent positions for
multiple strategies trading the same symbol. Champion is initially broker-backed
by Alpaca Paper. Challenger and Lab portfolios use independent internal
simulation ledgers unless separate paper accounts are available. Results always
identify execution mode and may not be compared without accounting for its fill
model.

## 3. Trade Plan revisions

A Trade Plan is immutable after publication. Any material change creates a new
revision linked to the prior revision. Approval references exactly one revision.

Material changes include:

- Quantity, maximum notional, or planned risk increase
- Entry price boundary or order-type change
- Initial invalidation/stop change
- Exit-lifecycle change
- Expiration extension
- Strategy or portfolio change
- Newly discovered event or data-quality condition that changes eligibility

## 4. Expected and Observed state

The system stores both:

- **Expected:** the locally intended effect of approved plans and acknowledged
  commands.
- **Observed:** the latest broker-reported cash, order, fill, and position state.

Observed broker state wins whenever they conflict, subject to freshness and
completeness. Each snapshot retains broker/source and ingestion timestamps.
Order and fill facts merge monotonically, so an older snapshot cannot erase a
newer event. If open orders, positions, or cash cannot be proven complete, the
system retains the discrepancy, quarantines new Live risk, and reconciles rather
than overwriting history.

## 5. Required invariants

Invariants 2–3 apply to future Agentic execution (per T11); today no code path
submits a real-account order.

1. Every external order side effect has a stable idempotency key.
2. A future Agentic entry Order Intent cannot reach submission without a valid,
   unexpired Approval for the same Trade Plan revision.
3. Revalidation must occur after approval and immediately before Agentic submit.
4. Filled quantity, not submitted quantity, determines actual position risk.
5. A protective order is considered active only after broker confirmation.
6. No order can reserve more cash than the portfolio has available under its
   settlement model.
7. Champion, Challenger, Lab, and Live P&L remain separately attributable.
8. Strategy parameters cannot change under an existing StrategyVersion ID.
9. Every generated claim used by a plan points to a retained ResearchPacket and
   source lineage.
10. AuditEvent records are append-only.
11. UTC timestamps never replace the original source time or exchange/session
   meaning.
12. A quarantined instrument, job, plan, or order cannot create new Live risk.
13. A partial entry fill is protected independently; the remaining entry is not
    allowed to continue while the filled quantity is unprotected.
14. Ambiguous Live submission outcomes become `UNKNOWN`; they are never resolved
    by blindly resubmitting the order.

## 6. Decision snapshot

To avoid hindsight reconstruction, each decision stores the exact information
available at that time:

- Source-document and market-data versions
- Feature values and universe membership
- Strategy and policy versions
- Research prompt, schema, model, and output hash
- Event calendar snapshot
- Cash/exposure snapshot
- Risk decision and rejection reasons
- Owner approval/rejection and decision latency

## 7. Evaluation linkage

Live and Paper Twin plans share a `decision_family_id` when they originate from
the same eligible opportunity. They retain separate Trade Plans, quantities,
orders, fills, and outcomes. This permits analysis without pretending that a
Paper fill and a Live fill are interchangeable.
