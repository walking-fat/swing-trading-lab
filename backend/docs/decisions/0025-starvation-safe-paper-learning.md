# ADR 0025: Starvation-safe autonomous Paper learning

- Status: Accepted
- Date: 2026-09-04
- Supersedes: the broad `BOOTSTRAP_REPLAY` admission rule in ADR 0021 and
  version 1 of its hypothesis-prompt and replay-verdict contracts

## Context

The initial autonomous Governor admitted a bootstrap hypothesis after broad
history and evaluation-count checks. Production evidence showed three liveness
and reproducibility problems: repeated parameter proposals consumed analysis
without adding evidence, old hypotheses could starve newer work in the replay
queue, and an `INCOMPLETE` trial could never mature at a later data cutoff.
Changing replay thresholds without changing the evaluator identity could also
allow an older, more permissive verdict to be interpreted under newer rules.

A lack of accepted signals is not the same as an accepted plan failing to reach
the broker. Treating both as “the strategy is too conservative” could relax a
strategy in response to an operational outage. Conversely, requiring closed
Paper trades before any hypothesis can be tested creates a permanent learning
deadlock when a strategy never produces a candidate.

## Decision

- `ELAPSED_EVIDENCE` remains the ordinary path and requires the existing
  deterministic closed-Paper evidence gate.
- At five consecutive closed sessions, the same exact-population checks may
  persist and email an `EARLY_DIAGNOSTIC_REPLAY` event and admit one bounded
  Challenger hypothesis to deterministic replay. The diagnostic requires zero
  `ACCEPTED`/`CAPACITY_SKIPPED` evaluations and zero published plans. Its replay
  verdict is explicitly `INCOMPLETE`, non-promotable, and carries no Paper or
  Live authority. It exists to start diagnosis sooner, not to shorten the
  promotion evidence window. One successful stored or duplicate-suppressed
  early experiment consumes the early slot for that base strategy version and
  parameter hash, so sessions six through nine do not spend tokens or send
  repeated notices. A model/provider failure before either terminal outcome is
  retryable; the diagnostic audit itself does not consume the slot. Day ten is
  evaluated independently and takes precedence over this early deduplication.
- Before that gate matures, `SIGNAL_STARVATION_REPLAY` may create one
  non-executable hypothesis only when the latest ten closed market sessions are
  consecutive in the canonical market calendar and every session has exactly
  one complete Paper-only 100-symbol universe release. For each session, the
  release member set and strategy-evaluation symbol set must match in both
  directions, every member must be evaluated once, no evaluation may be
  quarantined, and there must be zero `ACCEPTED` or `CAPACITY_SKIPPED`
  evaluations and zero published plans. A missing, incomplete, stale, or
  mismatched session closes the path; weekends and exchange holidays are not
  sessions. The ten-session path retains its existing deterministic promotion
  authority and is not weakened by the five-session diagnostic.
- `SIGNAL_STARVATION` describes deterministic strategy output only.
  `EXECUTION_STARVATION` describes accepted plans that do not submit or fill.
  Execution starvation is `NOT_ASSESSABLE` until append-only per-session
  evidence can prove provider, account, reconciliation, circuit-breaker,
  authority, and worker health for the entire executable window. It cannot
  qualify a hypothesis or a promotion.
- OpenAI remains a schema-constrained hypothesis generator with no execution or
  promotion authority. Its input includes prior parameter hashes and their
  latest deterministic verdicts. Version 2 of the hypothesis prompt forbids a
  previously tried parameter set. A repeated response is suppressed with
  append-only audit evidence and does not cause an unbounded model loop.
- Version 4 of the deterministic replay evaluator owns the current exact
  100-symbol universe, full 252-session lineage, portfolio, average-R, and
  drawdown non-inferiority rules. Verdicts from versions 1–3 cannot qualify a
  version 4 promotion.
- Trial scheduling prioritizes parameter sets that have never been evaluated.
  At the same evaluator and data cutoff, equivalent parameter sets share one
  verdict regardless of hypothesis prose. `REJECTED` is terminal for that base
  strategy and evaluator. `INCOMPLETE` may run again only after the data cutoff
  advances. `QUALIFIED` may run again at a later cutoff only while it remains
  unactivated. The Governor drains at most eight pending trials per cycle.
- None of these liveness rules relaxes profitability, positive-R,
  opportunity-rate, regime, walk-forward, holdout, drawdown, portfolio,
  reconciliation, circuit-breaker, or real-account boundaries. Automatic
  activation and rollback remain Paper-only and deterministic.
- A daily brief must say that Paper learning continues automatically. If its
  recommendation snapshot is unavailable, invalid, or stale, all actionable
  recommendation content fails closed; only fixed warnings and a bounded
  deterministic activity projection may be sent.

## Consequences

- A silent strategy can eventually propose a bounded alternative without
  pretending that a broken execution path is market evidence.
- Rejected parameter sets are not repeatedly replayed or re-proposed, while
  genuinely incomplete samples can mature as new sessions arrive.
- Prompt and evaluator decisions remain reproducible across deployments.
- Zero trading can still be the correct short-term outcome: the system may not
  manufacture Paper orders by weakening safety or performance gates.
