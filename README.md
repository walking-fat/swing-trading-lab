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
documented. M0 implementation is in progress: the repository, local Docker
Compose/PostgreSQL foundation, migrations, configuration safety gates, and
read-only provider adapters now exist. No production infrastructure,
credentials, or Live execution code exists.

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
- Live entries and risk-increasing changes: explicit human approval required
- Live risk-reducing exits: may be preauthorized inside an approved Trade Plan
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
- [External Account Setup](docs/setup/external-account-checklist.md)
- [Local Development Setup](docs/setup/local-development.md)
- [Architecture Decision Records](docs/decisions/README.md)

## Planned implementation order

1. Documentation, decision register, and acceptance criteria
2. Repository skeleton, local Docker Compose, PostgreSQL, and migrations
3. Massive market-data ingestion and normalized market calendar
4. Strategy engine and autonomous Alpaca Paper vertical slice
5. Reconciliation, evaluation, notifications, and circuit breakers
6. Read-only dashboard for Today, Research, Paper Lab, and Reviews
7. Robinhood read/reconciliation integration
8. Approval-gated Live Canary execution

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
