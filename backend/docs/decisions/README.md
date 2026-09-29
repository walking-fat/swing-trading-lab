# Architecture Decision Records

ADRs record decisions that materially constrain product behavior or
implementation. Accepted decisions are not silently rewritten; a later change
either creates a superseding ADR or is recorded in [owner-decisions](../../../docs/owner-decisions.md) or a dated task
entry in [HISTORY](../../../docs/upgrade/HISTORY.md). The superseded ADR's header says
so and links the replacement; its body stays as history.

| ADR | Decision | Status |
| --- | --- | --- |
| [0001](0001-separate-paper-and-live-brokers.md) | Alpaca Paper and Robinhood Agentic Cash | Accepted |
| [0002](0002-autonomous-paper-gated-live.md) | Autonomous Paper and approval-gated Live | Superseded in part by 0008 |
| [0003](0003-versioned-strategy-governance.md) | Immutable Champion and isolated Challengers | Superseded in part by 0021 |
| [0004](0004-v1-technology-stack.md) | Needs-driven Web UI, FastAPI, PostgreSQL, and Docker Compose | Superseded in part by owner-decisions (UI removed) |
| [0005](0005-selective-maker-checker.md) | Selective independent review for high-risk modules | Accepted |
| [0006](0006-paper-portfolio-isolation.md) | Broker-backed Champion and isolated simulated labs | Accepted |
| [0007](0007-champion-v1-trend-pullback.md) | Deterministic trend-pullback Champion V1 | Accepted |
| [0008](0008-paper-autonomous-live-advisory.md) | Autonomous Paper, advisory-only Live | Accepted |
| [0009](0009-single-aws-account-v1.md) | Single AWS account for V1 | Accepted |
| [0010](0010-cloud-evidence-backed-advisor.md) | Cloud evidence loop and advisory-only real-account guidance | Superseded in part by 0021 |
| [0011](0011-multi-candidate-paper-evidence-pool.md) | Multi-candidate evidence pool and bounded Paper execution slots | Superseded in part by 0022 |
| [0012](0012-champion-1-1-universe-admission.md) | Champion 1.1 deterministic broad-universe admission | Accepted |
| [0013](0013-immutable-shadow-outcomes.md) | Immutable multi-horizon shadow outcomes | Accepted |
| [0014](0014-three-slot-paper-portfolio.md) | Three-slot Champion Paper portfolio with exact broker/journal commitments | Superseded (capacity) by 0022 and T5 (15-v2) |
| [0015](0015-durable-owner-email-notifications.md) | Durable owner email notifications before Web Push | Superseded in part by owner-decisions (Email) |
| [0016](0016-independent-host-health-alerts.md) | Independent host health alerts with safe repetition | Superseded in part by T2, T12 |
| [0017](0017-paper-lifecycle-owner-notifications.md) | Durable Paper lifecycle owner notifications from immutable journals | Superseded in part by owner-decisions (Email) |
| [0018](0018-deterministic-paper-performance-attribution.md) | Deterministic Paper fill persistence and realized-performance attribution | Accepted |
| [0019](0019-all-candidate-decision-diagnostics.md) | All-candidate deterministic decision diagnostics | Superseded in part by 0023 |
| [0020](0020-non-executable-broad-market-discovery.md) | Immutable non-executable broad-market discovery queue | Superseded in part by 0021, 0022 |
| [0021](0021-cloud-autonomous-paper-governance.md) | Cloud-autonomous Paper strategy governance | Superseded in part by 0025 |
| [0022](0022-dynamic-paper-research-universe.md) | Daily 100-symbol Paper universe and 12-position research capacity | Accepted (capacity now 15, T5) |
| [0023](0023-concise-daily-paper-brief.md) | Concise daily Paper brief over complete private evidence | Superseded in part by owner-decisions (brief not emailed) |
| [0024](0024-alpha-vantage-earnings-calendar.md) | Alpha Vantage earnings calendar boundary | Accepted |
| [0025](0025-starvation-safe-paper-learning.md) | Starvation-safe autonomous Paper learning and versioned replay queues | Accepted |
| [0026](0026-signal-research-and-paper-experiments.md) | Independent signal research and owner-authorized Paper experiments | Accepted |
| [0027](0027-protected-position-stale-trade.md) | Bounded stale-trade admission for protected Paper holdings | Accepted |
| [0028](0028-execution-diagnostics.md) | Bounded non-authoritative execution diagnostics | Accepted |
| [0029](0029-bounded-health-classification.md) | Accepted degradation versus critical host/execution failure | Superseded in part by T2, T12 |
| [0030](0030-unavailable-profiles-and-planner-health.md) | Unavailable nomination evidence and durable planner task health | Accepted |
| [0031](0031-action-readiness-and-protection-reporting.md) | Separate execution readiness from protection observations | Superseded in part by T12 |
