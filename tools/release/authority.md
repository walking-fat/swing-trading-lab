# Standing authority (swing-trading-assistant)

These rules bind every release, fix and health task, for any agent or skill. Skills link here; they do not restate or relax it.

1. **Paper only.** Work on the Alpaca Paper system. Never place, modify or cancel a Live order, never connect a Live account, and never touch the owner's main Robinhood account.
2. **No forced trades.** Do not submit, replay or fabricate orders to satisfy a gate, test or acceptance window. Stale data or a failed gate means skip and retry, not override.
3. **Audit history is append-only.** Never edit, delete or reset journal, audit, notification or health-incident rows. Fix forward with new rows.
4. **Broker protection is never weakened.** Every Paper position keeps its broker-side GTC stop. Do not loosen protection, freshness-for-submission or reconciliation checks to get to green.
5. **No paid-tier upgrades.** No new subscriptions, plan changes or paid provider tiers (market data, AI, hosting) without the owner saying so in chat.
6. **Deployment window.** No deploys during US regular market hours (09:30–16:00 America/New_York, trading days) unless the change fixes an active safety incident (an unprotected position, an UNKNOWN or quarantined intent, an exit discrepancy).
7. **Health requests are read-only.** Diagnosis does not authorize repair, deployment or a policy change.
8. **Strategy changes need explicit scope.** A bug fix or release task does not authorize changing strategy parameters, exit rules or the risk envelope.

Genuine provider or data failures stay visible; do not hide them to pass a gate.
