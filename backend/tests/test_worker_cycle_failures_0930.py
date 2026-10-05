"""W-09a (PS-089): the 42 failed worker cycles of 2026-09-30.

Review: docs/reviews/2026-10-worker-cycle-failures-0930.md.

Production 2026-09-30, US session. At 13:45:37Z the worker claimed SNOW
(``core_technology``), the ninth ACTIVE plan and the fifth in that bucket. From
13:50Z the pending FTNT plan ``ed65f2fc`` (``core_technology``, published 09-28)
was ELIGIBLE on 41 cycles (plus one for the second FTNT plan ``4c250402``). The
candidate gate of that build only checked the plan's own frozen sizing snapshot,
so FTNT passed preflight; the atomic claim then rejected it with
PORTFOLIO_BUCKET_CONCENTRATION_LIMIT by raising an untyped PersistenceConflict,
which the cycle loop turned into FAILED_CLOSED / WORKER_CYCLE_FAILED. The failures
stopped at 15:04:58Z when FTNT exceeded its maximum entry and both plans were
canceled. Numbers below are the production values (trade_plans, signals and the
pre-entry checkpoints at 13:45:26Z and 13:46:48Z).

The mechanism was removed by claimgate (2c142a0, deployed 2026-10-02 00:16Z as
``govfix``): one rule set for the candidate gate and the claim, and a claim-time
policy rejection is a typed PortfolioPolicyClaimBlocked that ends the cycle
BLOCKED [EXPOSURE_INELIGIBLE]. These tests pin that behaviour to the 09-30 facts.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest
from test_entry_portfolio_policy_gate import (
    _cycle,
    _evidence,
    _hex,
    _prod_plan,
)
from test_paper_worker_runtime import (
    NOW,
    PORTFOLIO_COMMITMENT_HASH,
    PORTFOLIO_ID,
    FakeBootstrapBroker,
    FakeRepository,
    FixedCommitment,
    FixedDatabaseContext,
    FixedProviderContext,
    _pending,
)
from test_paper_worker_runtime import _plan as _test_plan

from swing_trading_assistant.paper_worker_runtime import (
    PostgresPaperPreflightAdapter,
    PostgresPendingPlanInputSource,
    VerifiedCandidateDatabaseContext,
    VerifiedCandidateProviderContext,
    VerifiedPaperCandidateContextSource,
)
from swing_trading_assistant.persistence import PersistenceConflict, PortfolioCommitment
from swing_trading_assistant.persistence.paper_execution import (
    PortfolioPolicyClaimBlocked,
    _validate_portfolio_claim,
    entry_portfolio_claim_reasons,
    entry_portfolio_policy_reasons,
)
from swing_trading_assistant.planning import PaperTradePlan
from swing_trading_assistant.portfolio_policy import (
    MAX_POSITIONS_PER_BUCKET,
    PortfolioPolicyEvidence,
    portfolio_capacity_reasons,
)
from swing_trading_assistant.worker import (
    EntryClaimGateBlocked,
    WorkerCycleStatus,
    _preflight_reason_codes,
)
from swing_trading_assistant.workflows import PaperBootstrapWorkflow

# symbol, bucket, planned_risk, maximum_notional of the eight plans ACTIVE at
# 13:45:00Z on 2026-09-30 (IGV closed 10-02; the rest are still ACTIVE).
ACTIVE_BEFORE_SNOW = (
    ("TMO", "dynamic_candidate", "226.26", "6012.99"),
    ("PANW", "core_technology", "223.36", "3033.52"),
    ("XOM", "dynamic_candidate", "238.00", "5503.92"),
    ("NVDA", "core_technology", "243.02", "6610.84"),
    ("VGT", "technology_etf", "239.46", "9867.00"),
    ("IGV", "technology_etf", "121.23", "2912.76"),
    ("ANET", "core_technology", "234.00", "3776.58"),
    ("CRWD", "core_technology", "482.77", "6081.89"),
)
SNOW_ACTIVE = ("SNOW", "core_technology", "479.80", "6738.20")  # claimed 13:45:37Z
ACTIVE_AFTER_SNOW = (*ACTIVE_BEFORE_SNOW, SNOW_ACTIVE)

# Pre-entry checkpoint account facts (paper_account_observations).
ACCOUNT_13_45_26 = (Decimal("99353.59"), Decimal("55373.22"), Decimal("77363.40"))
ACCOUNT_13_46_48 = (Decimal("99232.77"), Decimal("48656.22"), Decimal("70594.94"))

# The two pending FTNT plans (trade_plans): published 09-28 and 09-30.
FTNT_ED65F2FC = _prod_plan("FTNT", "6d3121ce7e3c" + "0" * 52, "492.00", "7373.85")
FTNT_4C250402 = _prod_plan("FTNT", "2dc05d851f3d" + "0" * 52, "485.94", "7537.74")


def _commitment(active: tuple[tuple[str, str, str, str], ...]) -> PortfolioCommitment:
    return PortfolioCommitment(
        portfolio_id=PORTFOLIO_ID,
        positions={},
        active_plan_count=len(active),
        decision_hashes=tuple(_hex(symbol) for symbol, *_ in active),
        symbols=tuple(symbol for symbol, *_ in active),
        signal_sessions=tuple("2026-09-29" for _ in active),
        planned_risk=sum((Decimal(risk) for _, _, risk, _ in active), Decimal("0")),
        maximum_notional=sum((Decimal(notional) for *_, notional in active), Decimal("0")),
        complete=True,
        snapshot_hash=PORTFOLIO_COMMITMENT_HASH,
        policy_evidence=tuple(_evidence(symbol, bucket) for symbol, bucket, *_ in active),
    )


def _ftnt_evidence(plan: PaperTradePlan) -> PortfolioPolicyEvidence:
    return _evidence(plan.symbol, "core_technology")


def test_0930_snow_activation_filled_the_core_technology_bucket() -> None:
    before = _commitment(ACTIVE_BEFORE_SNOW)
    after = _commitment(ACTIVE_AFTER_SNOW)
    assert sum(item.bucket == "core_technology" for item in before.policy_evidence) == 4
    assert sum(
        item.bucket == "core_technology" for item in after.policy_evidence
    ) == MAX_POSITIONS_PER_BUCKET == 5


@pytest.mark.parametrize("plan", (FTNT_ED65F2FC, FTNT_4C250402))
def test_0930_ftnt_was_allowed_before_snow_and_bucket_blocked_after(plan: PaperTradePlan) -> None:
    equity, cash, buying_power = ACCOUNT_13_45_26
    assert entry_portfolio_claim_reasons(
        plan=plan,
        commitment=_commitment(ACTIVE_BEFORE_SNOW),
        candidate_policy_evidence=_ftnt_evidence(plan),
        equity=equity,
        cash=cash,
        buying_power=buying_power,
    ) == ()

    equity, cash, buying_power = ACCOUNT_13_46_48
    after = _commitment(ACTIVE_AFTER_SNOW)
    # Capacity is not the cause: 9/15 slots, risk 2487.90 + 492.00 <= 5953.97
    # (6 % of equity), notional 50537.70 + 7373.85 <= equity, 7373.85 <= cash
    # 48656.22 and buying power 70594.94.
    assert portfolio_capacity_reasons(
        active_plan_count=after.active_plan_count,
        committed_risk=after.planned_risk,
        committed_notional=after.maximum_notional,
        candidate_risk=plan.planned_risk,
        candidate_notional=plan.maximum_notional,
        equity=equity,
        cash=cash,
        buying_power=buying_power,
    ) == ()
    assert entry_portfolio_policy_reasons(
        plan=plan, commitment=after, candidate_policy_evidence=_ftnt_evidence(plan),
    ) == ("PORTFOLIO_BUCKET_CONCENTRATION_LIMIT",)
    assert entry_portfolio_claim_reasons(
        plan=plan,
        commitment=after,
        candidate_policy_evidence=_ftnt_evidence(plan),
        equity=equity,
        cash=cash,
        buying_power=buying_power,
    ) == ("PORTFOLIO_BUCKET_CONCENTRATION_LIMIT",)


def test_0930_claim_rejection_is_typed_and_names_the_bucket_rule() -> None:
    equity, cash, buying_power = ACCOUNT_13_46_48
    row = {
        "checkpoint_equity": equity,
        "checkpoint_cash": cash,
        "checkpoint_buying_power": buying_power,
    }
    with pytest.raises(PortfolioPolicyClaimBlocked) as blocked:
        _validate_portfolio_claim(
            row,  # type: ignore[arg-type]
            FTNT_ED65F2FC,
            _commitment(ACTIVE_AFTER_SNOW),
            candidate_policy_evidence=_ftnt_evidence(FTNT_ED65F2FC),
        )
    assert blocked.value.reason_codes == ("PORTFOLIO_BUCKET_CONCENTRATION_LIMIT",)
    # Before claimgate the same rejection was this untyped conflict.
    assert isinstance(blocked.value, PersistenceConflict)


def test_0930_mechanism_untyped_conflict_failed_the_cycle_closed() -> None:
    """The 09-30 build: PersistenceConflict out of the claim -> WORKER_CYCLE_FAILED."""
    events, report = _cycle(
        PersistenceConflict("Triggered ENTRY violates the Paper research portfolio policy.")
    )
    assert events == ["recovery", "exit-recovery", "preflight", "recovery", "claim"]
    assert report.status == WorkerCycleStatus.FAILED_CLOSED  # type: ignore[attr-defined]
    assert report.reason_codes == ("WORKER_CYCLE_FAILED",)  # type: ignore[attr-defined]


def test_0930_fixed_claim_block_ends_the_cycle_blocked_not_failed() -> None:
    """Since claimgate: the typed block is an entry gate, the cycle stays healthy."""
    events, report = _cycle(
        EntryClaimGateBlocked(
            ("PLAN_CONTEXT_GATES_BLOCKED", "PORTFOLIO_BUCKET_CONCENTRATION_LIMIT")
        )
    )
    assert events == ["recovery", "exit-recovery", "preflight", "recovery", "claim"]
    assert report.status == WorkerCycleStatus.BLOCKED  # type: ignore[attr-defined]
    assert report.reason_codes == ("EXPOSURE_INELIGIBLE",)  # type: ignore[attr-defined]
    assert report.claimed_new_intent is False  # type: ignore[attr-defined]
    assert report.submission_attempted is False  # type: ignore[attr-defined]


class _PolicyEvidence:
    def entry_policy_evidence(self, *, decision_hash: str) -> PortfolioPolicyEvidence | None:
        plan = next(
            item for item in (FTNT_ED65F2FC, FTNT_4C250402) if item.decision_hash == decision_hash
        )
        return _ftnt_evidence(plan)

    def entry_policy_sector(self, *, decision_hash: str) -> str | None:
        return None  # plans published before the sector policy


class _AfterSnowContext:
    """Candidate context with the 09-30 13:46Z commitment (nine ACTIVE, five core_technology)."""

    def inputs_for_candidate(self, *, plan: PaperTradePlan, now: object) -> object:
        database = VerifiedCandidateDatabaseContext(
            portfolio_id=PORTFOLIO_ID,
            decision_hash=plan.decision_hash,
            symbol=plan.symbol,
            evaluated_at=NOW,
            instrument_ids={},
            instrument_mapping_complete=True,
            expected_positions={},
            expected_positions_complete=True,
            data_lineage_complete=True,
            data_lineage_fresh=True,
            research_policy_complete=True,
            research_eligible=True,
            exposure_snapshot_complete=True,
            exposure_eligible=True,  # the plan's own frozen sizing snapshot fits (09-30 gate)
            aggregate_breaker_state_complete=True,
            kill_switch_engaged=False,
        )
        source = VerifiedPaperCandidateContextSource(
            database=FixedDatabaseContext(database),
            provider=FixedProviderContext(  # type: ignore[arg-type]
                VerifiedCandidateProviderContext(
                    symbol=plan.symbol,
                    observed_at=NOW,
                    complete=True,
                    market_session_open=True,
                    event_eligible=True,
                    market_session_open_at=NOW - timedelta(hours=1),
                    market_session_close_at=NOW + timedelta(hours=1),
                )
            ),
            commitments=FixedCommitment(_commitment(ACTIVE_AFTER_SNOW)),
            policy_evidence=_PolicyEvidence(),
        )
        return source.inputs_for_candidate(plan=plan, now=now)  # type: ignore[arg-type]


def test_0930_both_pending_ftnt_plans_are_gate_blocked_without_a_claim() -> None:
    """Two pending plans on one symbol, both policy-blocked: a healthy BLOCKED cycle."""
    repository = FakeRepository()
    repository.pending = (_pending(FTNT_ED65F2FC), _pending(FTNT_4C250402))
    source = PostgresPendingPlanInputSource(
        repository=repository, context=_AfterSnowContext(),  # type: ignore[arg-type]
    )
    for plan in (FTNT_ED65F2FC, FTNT_4C250402):
        inputs = _AfterSnowContext().inputs_for_candidate(plan=plan, now=NOW)
        assert inputs is not None
        assert inputs.exposure_eligible is False  # type: ignore[attr-defined]
        assert inputs.portfolio_policy_reasons == (  # type: ignore[attr-defined]
            "PORTFOLIO_BUCKET_CONCENTRATION_LIMIT",
        )

    preflight = PostgresPaperPreflightAdapter(
        repository=repository,
        bootstrap=PaperBootstrapWorkflow(FakeBootstrapBroker()),
        inputs=source,
    ).run_preflight(now=NOW)

    assert preflight.exposure_eligible is False
    assert not preflight.safe_for_new_entry
    assert _preflight_reason_codes(preflight, NOW) == ("EXPOSURE_INELIGIBLE",)
    assert repository.claim_values is None


def test_0930_a_plan_outside_the_full_bucket_is_still_eligible() -> None:
    """Sanity: the rule is the bucket, not the ninth slot (MRK dynamic_candidate, 2 of 5)."""
    mrk = replace(
        _test_plan(), symbol="MRK", decision_hash="e86ddb387611" + "0" * 52,
        planned_risk=Decimal("488.60"), maximum_notional=Decimal("10651.20"),
        portfolio_policy_version="champion-paper-research-15-v2",
    )
    equity, cash, buying_power = ACCOUNT_13_46_48
    assert entry_portfolio_claim_reasons(
        plan=mrk,
        commitment=_commitment(ACTIVE_AFTER_SNOW),
        candidate_policy_evidence=_evidence("MRK", "dynamic_candidate"),
        equity=equity,
        cash=cash,
        buying_power=buying_power,
    ) == ()
