# Swing Trading Assistant

Swing Trading Assistant is a private, self-hosted research, paper-trading, and
human-approved execution system for US equities and ETFs. It is designed for a
single owner learning swing trading with an initial account size of roughly
a small fixed amount.

The system is not intended to discover a magical financial model. Its purpose
is to make a versioned trading process observable, testable, risk-bounded, and
progressively easier to execute.

## Current status

The accepted product, architecture, risk policy, and Champion V1 strategy are
documented. The current M1/M2 increment implements normalized daily-bar
ingestion, deterministic Champion evaluation and ranking, immutable Paper Trade
Plans, quote activation, a journal-first Alpaca Paper order lifecycle,
broker-observed reconciliation, circuit breakers, append-only audits, database
readiness, and strict provider boundaries. The OpenAI Responses adapter is
limited to structured research and explanation.

The broker-application slice covers entry, partial-fill protection, entry
remainder cancellation, and journal-first application and recovery of Champion
exit actions. A pure, deterministic Champion exit state machine covers the
`+1.5R` reduction, runner stop, earnings exit, and holding-day-10 rules. The
default unattended Paper worker now composes verified database candidate context
and a bounded typed exit-observation source. The accepted
`champion-paper-3slot-v1` policy can publish and supervise at most three
same-session Champion plans while enforcing exact broker/journal position and
open-order commitments, aggregate risk/notional limits, and atomic claim/exit
serialization. All execution gates remain disabled by default. A supervised
no-plan Paper dry canary reached the expected fail-closed boundary, but no
order-bearing canary has occurred, so this must not be described as full
Champion Paper validation.

Offline and containerized tests, static Alembic SQL generation, Docker startup,
PostgreSQL health, repeatable online migrations, and API/worker readiness pass
locally. A mode-600 ignored `.env` is now present in this worktree, but real
read-only provider smoke, a six-ETF PLAN_ONLY cycle, and a no-plan Paper dry
canary now pass. The first order-bearing supervised Alpaca Paper canary remains
pending. The Paper submission path exists but is
disabled by default, requires `APP_ENV=paper`, a separate connectivity gate,
fresh complete reconciliation, and an explicitly armed broker client. Live
execution remains rejected at startup and has no implementation path.

Every execution defect and credible failure mode is assigned a permanent
scenario ID in the Paper Safety Scenario Catalog. Applicable scenario tests are
release requirements for every strategy or execution change.

## V1 operating model

- Market: US stocks and ordinary ETFs
- Primary live focus: technology and its upstream/downstream supply chain
- Holding period: approximately 1–10 trading days
- Direction: long only
- Leverage, short selling, and options: disabled
- Broker-backed Champion Paper: Alpaca Paper
- Challenger/Lab Paper: isolated internal ledgers unless separate broker paper
  accounts are available
- Live broker: Robinhood Agentic Cash
- Paper execution: autonomous and continuously running
- Live account: decision support only; the owner manually decides and places every
  buy, sell, or hold action
- Future Live automation: out of scope unless accepted as a separate decision and
  implemented behind new capability and safety reviews
- Data: Massive Starter plus official public sources
- AI: a structured research and explanation layer, not an autonomous strategy
  author

## Documentation map

- [Product Vision](docs/00-product-vision.md)
- [Business Requirements](docs/01-business-requirements.md)
- [Trading and Risk Policy](docs/02-trading-and-risk-policy.md)
- [V1 Product Requirements](docs/03-v1-product-requirements.md)
- [High-Level Design](docs/04-high-level-design.md)
- [Domain Model](docs/05-domain-model.md)
- [Delivery Plan and Decision Register](docs/06-delivery-plan-and-decision-register.md)
- [Champion V1 Strategy](docs/07-champion-v1-strategy.md)
- [M1 Low-Level Design](docs/08-m1-low-level-design.md)
- [Paper Safety Scenario Catalog](docs/10-paper-safety-scenario-catalog.md)
- [Offline Verification Report](docs/11-offline-verification-report.md)
- [Cloud Operations Runbook](docs/setup/cloud-operations.md)
- [External Account Setup](docs/setup/external-account-checklist.md)
- [Local Development Setup](docs/setup/local-development.md)
- [Architecture Decision Records](docs/decisions/README.md)

## Planned implementation order

1. Documentation, decision register, and acceptance criteria
2. Repository skeleton, local Docker Compose, PostgreSQL, and migrations
3. Massive market-data ingestion and normalized market calendar
4. Strategy evaluation and audited, plan-only Alpaca Paper vertical slice
5. Reviewed Paper order lifecycle and autonomous submission gate
6. Reconciliation, evaluation, durable owner notifications, and circuit breakers
7. Read-only dashboard for Today, Research, Paper Lab, and Reviews
8. Robinhood read-only reconciliation and manual decision support
9. Reconsider any Live automation only through a separate future decision

Paper trading should begin as early as safely possible and continue while the
dashboard and live integration are being built.

## Secret-handling rule

Never commit API keys, brokerage credentials, session tokens, account numbers,
or raw authentication payloads. Local development will use an ignored `.env`
file; deployment will use an encrypted secret store or root-readable runtime
environment file. The browser must never receive provider secrets.

## Disclaimer

This is personal decision-support software, not a guarantee of profit or a
substitute for professional financial, tax, or legal advice. Live controls are
designed to reduce operational risk, not eliminate market loss.
