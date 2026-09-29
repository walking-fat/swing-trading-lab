# ADR 0021: Cloud-autonomous Paper strategy governance

- Status: Superseded in part by ADR 0025
- Date: 2026-09-03
- Supersedes: the human-approval requirement for Paper Champion promotion in
  ADR 0003 and ADR 0020

## Context

The product owner does not want to act as the financial reviewer for routine
strategy evolution or keep a Codex session or local computer running. The
production objective is a Lightsail-resident loop that discovers candidates,
collects Paper and shadow evidence, proposes bounded strategy hypotheses,
validates them, promotes or rolls them back, and publishes real-account advice.

Giving one LLM response authority to approve itself, edit arbitrary source
code, or submit real orders would make results irreproducible and couple model
failure to financial authority. Requiring the owner to judge every financial
hypothesis would fail the product objective.

## Decision

- OpenAI is a hypothesis generator and explanation layer. It may emit only a
  versioned, schema-constrained strategy or parameter proposal from an allowed
  strategy family. Its output is immutable evidence, never executable code.
- Hypothesis generation uses two evidence modes. `BOOTSTRAP_REPLAY` permits a
  proposal after at least 50 Core symbols have 252 aligned complete sessions
  and at least 50 symbols have deterministic evaluations, even when elapsed
  closed-trade evidence is not yet sufficient. `ELAPSED_EVIDENCE` takes over
  once the Paper/shadow sample gate is satisfied. Bootstrap proposals receive
  no execution or promotion authority; they exist to prevent a sparse initial
  strategy from deadlocking its own learning loop.
- A separate deterministic evaluator owns acceptance. It must run reproducible
  backtests, chronological walk-forward and untouched holdout evaluation,
  Paper/shadow comparison, cost and slippage assumptions, minimum-sample and
  regime-coverage gates, opportunity-rate checks, and risk-bound checks. A
  strategy cannot qualify merely by avoiding trades and therefore reporting a
  small drawdown.
- A qualifying Challenger may be promoted automatically to Paper Champion.
  Promotion creates a new immutable strategy and policy version; it never edits
  historical versions. A degradation or invariant breach automatically freezes
  new entries and rolls back to the last qualified Paper Champion.
- Promotion and rollback require a fresh complete clear Alpaca Paper checkpoint,
  no open position, no nonterminal entry, and no open execution circuit breaker.
  The promoted release is assessed only from immutable, quantity-reconciled
  Paper fills. An evidence invariant failure freezes immediately; five
  consecutive losses are an early hard guard; otherwise average-R and maximum-
  drawdown rollback gates require at least eight complete closed trades so that
  one ordinary loss cannot roll back a release by itself.
- Strategy activation, freeze, and rollback are append-only events and produce
  idempotent owner notifications. A frozen event removes Paper planning and
  execution authority immediately. No activation event may grant Live authority.
- Automatic Paper promotion cannot increase the owner's hard risk envelope,
  weaken reconciliation or circuit breakers, create arbitrary code, change
  broker credentials, or grant real-account order authority.
- Universe discovery may automatically create a versioned Core proposal only
  after deterministic profile, history, corporate-action, spread, duplication,
  and diversity checks. Admission uses the same immutable promotion record and
  remains non-executable until the new manifest version is activated by the
  deterministic governor.
- The cloud loop publishes a concise daily recommendation list and analysis by
  email. Full reports, evidence, promotion decisions, and rollback reasons stay
  in PostgreSQL. No local agent is required for routine operation.
- Real-account advice is automatic, but real-account order submission remains
  disabled in the current scope. Later autonomous real execution requires a
  separate capability decision, broker integration, bounded capital mandate,
  and live-specific safety validation; Paper promotion alone cannot enable it.
- Codex is an engineering tool for defects and new strategy families, not part
  of the production scheduler, evaluator, approval path, or monitoring loop.

## Consequences

- The owner approves the hard mandate and safety envelope rather than each
  financial hypothesis.
- Normal strategy iteration continues with the owner's computer off.
- Autonomous improvement is limited to testable declarative strategy space;
  genuinely new algorithms still require an engineering release.
- Statistical readiness still requires real elapsed market time and cannot be
  inferred from software completion.
