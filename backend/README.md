# Swing Trading Assistant — Backend

Swing Trading Assistant is a private, self-hosted research and autonomous
paper-trading system for US equities and ETFs. It is designed for one owner and
the USD 100,000 Alpaca Paper account. Real-account connectivity and execution
are not part of 1.x.

The goal is not to promise a magical financial model. The system makes a
versioned trading process observable, testable, risk-bounded, and capable of
improving through evidence.

## Current status

Version 1.x is deployed on Lightsail as a cloud-autonomous loop:

`discovery -> validation -> Paper planning/execution -> outcomes -> OpenAI hypothesis -> deterministic replay/walk-forward/holdout -> Paper-only promotion/freeze/rollback -> owner recommendations and alerts`

The daily immutable research universe contains 54 reviewed anchors and up to 46
qualified dynamic equities. The portfolio permits at most 12 concurrent Paper
positions, with per-position, aggregate-risk, gross-notional, bucket, ETF, and
correlation limits. Entry, partial-fill protection, cancellation, exits,
reconciliation, recovery, circuit breakers, and append-only audit evidence are
implemented. OpenAI produces bounded analysis and structured hypotheses; an
independent deterministic Governor decides whether a Challenger may receive
Paper authority. No local Codex task is required for normal operation.

Paper submission remains disabled by default in local development. Production
requires `APP_ENV=paper`, explicit provider and submission gates, fresh complete
broker reconciliation, and the separate in-process broker arm. Live execution
is rejected and has no 1.x adapter.

Every execution defect and credible failure mode receives a permanent scenario
ID in the Paper Safety Scenario Catalog. Applicable scenario tests are release
requirements for every strategy or execution change.

## 1.x operating model

- Market: US stocks and ordinary ETFs
- Holding period: approximately 1–10 trading days
- Direction: long only
- Leverage, short selling, and options: disabled
- Broker-backed Champion Paper: Alpaca Paper
- Challenger/Lab Paper: isolated deterministic replay and Paper-only releases
- Paper execution: autonomous and continuously running on Lightsail
- Real holdings, real broker connectivity, and real orders: deferred to 2.0+
- Data: Massive Stocks plus Alpha Vantage earnings evidence
- AI: concise daily analysis and schema-constrained strategy hypotheses; never
  direct execution authority

## Documentation map

- [Product Vision](docs/00-product-vision.md)
- [Business Requirements](docs/01-business-requirements.md)
- [Trading and Risk Policy](docs/02-trading-and-risk-policy.md)
- [1.x Product Requirements](docs/03-v1-product-requirements.md)
- [High-Level Design](docs/04-high-level-design.md)
- [Domain Model](docs/05-domain-model.md)
- [Delivery Plan and Decision Register](docs/06-delivery-plan-and-decision-register.md)
- [Champion Strategy](docs/07-champion-v1-strategy.md)
- [Low-Level Design](docs/08-m1-low-level-design.md)
- [Implementation Handoff](docs/09-implementation-handoff.md)
- [Paper Safety Scenario Catalog](docs/10-paper-safety-scenario-catalog.md)
- [Release Evidence Index](docs/11-offline-verification-report.md)
- [Cloud Operations Runbook](docs/setup/cloud-operations.md)
- [External Account Setup](docs/setup/external-account-checklist.md)
- [Local Development Setup](docs/setup/local-development.md)
- [Architecture Decision Records](docs/decisions/README.md)

The current accepted release and verification baseline is maintained in the
[release evidence index](docs/11-offline-verification-report.md). The private UI is developed separately in `../frontend/`; its design is in
[the shared product document](../docs/12-ui-product-and-technical-design.md).

## Offline account-review foundation

The reusable account contracts and deterministic analysis service now have a
fixture-only local import/review/event workflow. This is not connected Robinhood
monitoring: no real account data, broker clients, credentials, LLM calls, or order
submission are used. SQLite here is an isolated verification adapter, not a second
production trading ledger. Paper-derived signals do not establish Live suitability.

From `backend/`, with the existing development environment installed:

```sh
mkdir -p data
PYTHONPATH=src python scripts/account_review.py --store data/account-review.sqlite import examples/account-review-fixture.json
PYTHONPATH=src python scripts/account_review.py --store data/account-review.sqlite event examples/account-review-decision.json
PYTHONPATH=src python scripts/account_review.py --store data/account-review.sqlite review fixture:robinhood-demo
```

The example deliberately uses a synthetic symbol, prices, hashes, and historical
timestamps. Its freshness becomes stale naturally; importing it never refreshes
source time. Output includes as-of holdings weights (not total portfolio weights),
known/missing account facts, legacy/strategy ownership, conditional signal windows,
mandate gaps, and persisted owner decisions. FILL and OUTCOME events link by
account/recommendation/execution identity; rejected and unexecuted research remains
visible. Fill cash flow is not reported as profit without verified lot accounting.
Every current output remains non-executable, with no proposed executable quantity.

`AccountSnapshot`, `ResearchRecord`, `ReviewEvent`, `analyze_portfolio`, and
`assess_recommendation` can be reused by the existing application. Only the current
SQLite adapter/CLI restrict ingestion to explicitly marked `FIXTURE` records and
`fixture:` account IDs. Production persistence/API/UI wiring, read-only broker
ingestion, verified valuation/sizing and lot-matched return accounting remain
integration gaps; this release does not claim those capabilities.
This observation ledger is not a complete suitability or recommendation engine;
sector/correlation assessment is not implemented. Entry-window validation applies
only to long-entry BUY fills, not later SELL exits. An expired entry window does
not expire a holding; exit-policy compliance remains unavailable without verified
exit evidence, and recorded owner approval never creates broker authority.

## Secret-handling rule

Never commit API keys, brokerage credentials, session tokens, account numbers,
or raw authentication payloads. Local development uses an ignored mode-600
`.env`; deployment uses root-readable runtime environment files. The browser
must never receive provider secrets.

## Disclaimer

This is personal research software, not a guarantee of profit or a substitute
for professional financial, tax, or legal advice. Safety controls reduce
operational risk; they do not eliminate market loss.
