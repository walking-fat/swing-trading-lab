# ADR 0002: Autonomous Paper and Approval-Gated Live

- Status: Superseded in part by ADR 0008
- Date: 2026-08-13

## Context

Paper trading is intended to test strategies without human selection bias. Live
capital requires additional protection while the owner and system are learning.
The long-term direction is lower-friction approval, but not unrestricted early
autonomy.

## Decision

Paper portfolios independently execute their declared strategies. Live entries
and risk-increasing changes require owner approval of an immutable, bounded Trade
Plan. Risk-reducing exits declared in the approved plan may execute without a
second approval.

Live capability rolls out through Paper, read-only, dry-run, Canary, and
Controlled gates. Gates depend on evidence and capability, not a hard four-week
schedule. ADR 0008 later replaced the Live-execution portion with an
advisory-only, fully manual real-account boundary; the autonomous Paper decision
remains accepted.

## Consequences

- Paper results preserve a meaningful autonomous control group.
- Live response time includes human approval and must be measured separately.
- Approvals need expiration and pre-submit revalidation.
- Failure to respond defaults to no new risk while existing protection remains.
