"""Candidate gate and atomic claim apply one portfolio policy (2026-10-01 incident).

Production 2026-10-01: nine ACTIVE plans, five of them ``core_technology``
(PANW, NVDA, ANET, CRWD, SNOW). The pending AMD plan (``core_technology``)
triggered; the candidate gate called it exposure eligible, but the atomic claim
rejected it with PORTFOLIO_BUCKET_CONCENTRATION_LIMIT and every cycle failed
with WORKER_CYCLE_FAILED. Numbers below are the production values.
"""

from __future__ import annotations

import hashlib
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest
from test_paper_worker_runtime import (
    CHECKPOINT_ID,
    KNOWN_OPEN_ORDERS_HASH,
    KNOWN_ORDERS_HASH,
    NOW,
    PORTFOLIO_COMMITMENT_HASH,
    PORTFOLIO_ID,
    RECENT_SEMANTIC_HASH,
    FakeBootstrapBroker,
    FakeRepository,
    FixedCommitment,
    FixedDatabaseContext,
    FixedInputs,
    FixedProviderContext,
    FixedQuoteSource,
    _account,
    _gates,
    _inputs,
    _pending,
    _plan,
)
from test_worker import FakeClaims, FakeFactory, _runtime, _settings

from swing_trading_assistant.execution import ApprovalStatus, ExecutionApproval
from swing_trading_assistant.paper_worker_runtime import (
    PostgresPaperPreflightAdapter,
    PostgresPendingPlanInputSource,
    PostgresTriggeredClaimAdapter,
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
    PortfolioPolicyEvidence,
    portfolio_capacity_reasons,
)
from swing_trading_assistant.worker import (
    EntryClaimGateBlocked,
    WorkerCycleStatus,
    _preflight_reason_codes,
    run_worker_cycle,
)
from swing_trading_assistant.workflows import PaperBootstrapWorkflow

PROD_EQUITY = Decimal("99339.66")
PROD_CASH = Decimal("48656.21")
PROD_BUYING_POWER = Decimal("70609.63")
# symbol, bucket, planned_risk, maximum_notional of the nine ACTIVE plans.
PROD_ACTIVE = (
    ("IGV", "technology_etf", "121.23", "2912.76"),
    ("TMO", "dynamic_candidate", "226.26", "6012.99"),
    ("PANW", "core_technology", "223.36", "3033.52"),
    ("XOM", "dynamic_candidate", "238.00", "5503.92"),
    ("VGT", "technology_etf", "239.46", "9867.00"),
    ("NVDA", "core_technology", "243.02", "6610.84"),
    ("ANET", "core_technology", "234.00", "3776.58"),
    ("CRWD", "core_technology", "482.77", "6081.89"),
    ("SNOW", "core_technology", "479.80", "6738.20"),
)


def _hex(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _evidence(symbol: str, bucket: str) -> PortfolioPolicyEvidence:
    """61 sessions of deterministic, mutually uncorrelated closes."""
    sessions = tuple(
        (date(2026, 6, 1) + timedelta(days=index)).isoformat() for index in range(61)
    )
    closes: list[Decimal] = []
    price = Decimal("100")
    for index in range(61):
        step = int(_hex(f"{symbol}:{index}")[:4], 16) / 65535 - 0.5
        price = price * (Decimal("1") + Decimal(str(round(step / 20, 6))))
        closes.append(price.quantize(Decimal("0.0001")))
    return PortfolioPolicyEvidence(
        symbol=symbol,
        bucket=bucket,
        sessions=sessions,
        closes=tuple(closes),
        bar_content_hashes=tuple(_hex(f"{symbol}:{session}") for session in sessions),
    )


def _prod_commitment() -> PortfolioCommitment:
    return PortfolioCommitment(
        portfolio_id=PORTFOLIO_ID,
        positions={},
        active_plan_count=len(PROD_ACTIVE),
        decision_hashes=tuple(_hex(symbol) for symbol, *_ in PROD_ACTIVE),
        symbols=tuple(symbol for symbol, *_ in PROD_ACTIVE),
        signal_sessions=tuple("2026-09-29" for _ in PROD_ACTIVE),
        planned_risk=sum((Decimal(risk) for _, _, risk, _ in PROD_ACTIVE), Decimal("0")),
        maximum_notional=sum(
            (Decimal(notional) for *_, notional in PROD_ACTIVE), Decimal("0")
        ),
        complete=True,
        snapshot_hash=PORTFOLIO_COMMITMENT_HASH,
        policy_evidence=tuple(_evidence(symbol, bucket) for symbol, bucket, *_ in PROD_ACTIVE),
    )


def _prod_plan(symbol: str, decision_hash: str, risk: str, notional: str) -> PaperTradePlan:
    return replace(
        _plan(),
        symbol=symbol,
        decision_hash=decision_hash,
        planned_risk=Decimal(risk),
        maximum_notional=Decimal(notional),
        portfolio_policy_version="champion-paper-research-15-v2",
    )


AMD = _prod_plan("AMD", "d8019211ce01" + "0" * 52, "475.86", "8735.86")
FTNT = _prod_plan("FTNT", "78c0789242de" + "0" * 52, "490.28", "6199.22")
# A pending plan in a bucket with room (dynamic_candidate holds 2 of 5).
MRK = _prod_plan("MRK", "e86ddb387611" + "0" * 52, "488.60", "10651.20")
BUCKETS = {"AMD": "core_technology", "FTNT": "core_technology", "MRK": "dynamic_candidate"}


class FixedPolicyEvidence:
    def entry_policy_evidence(self, *, decision_hash: str) -> PortfolioPolicyEvidence | None:
        plan = next(item for item in (AMD, FTNT, MRK) if item.decision_hash == decision_hash)
        return _evidence(plan.symbol, BUCKETS[plan.symbol])

    def entry_policy_sector(self, *, decision_hash: str) -> str | None:
        return None  # plans published before the sector policy


def _context(
    plan: PaperTradePlan, *, with_policy: bool = True
) -> VerifiedPaperCandidateContextSource:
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
        exposure_eligible=True,  # the plan's own frozen sizing snapshot fits
        aggregate_breaker_state_complete=True,
        kill_switch_engaged=False,
    )
    return VerifiedPaperCandidateContextSource(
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
        commitments=FixedCommitment(_prod_commitment()),
        policy_evidence=FixedPolicyEvidence() if with_policy else None,
    )


class PerPlanContext:
    def inputs_for_candidate(self, *, plan: PaperTradePlan, now: datetime) -> object:
        return _context(plan).inputs_for_candidate(plan=plan, now=now)


def test_prod_case_fails_only_the_core_technology_bucket_limit() -> None:
    commitment = _prod_commitment()
    # Capacity is not the cause: 9/15 slots, risk 2963.76 <= 5960.38 (6%),
    # notional 59273.56 <= equity, 8735.86 <= cash and buying power.
    assert portfolio_capacity_reasons(
        active_plan_count=9,
        committed_risk=commitment.planned_risk,
        committed_notional=commitment.maximum_notional,
        candidate_risk=AMD.planned_risk,
        candidate_notional=AMD.maximum_notional,
        equity=PROD_EQUITY,
        cash=PROD_CASH,
        buying_power=PROD_BUYING_POWER,
    ) == ()
    for plan in (AMD, FTNT):
        assert entry_portfolio_claim_reasons(
            plan=plan,
            commitment=commitment,
            candidate_policy_evidence=_evidence(plan.symbol, "core_technology"),
            equity=PROD_EQUITY,
            cash=PROD_CASH,
            buying_power=PROD_BUYING_POWER,
        ) == ("PORTFOLIO_BUCKET_CONCENTRATION_LIMIT",)
    assert entry_portfolio_claim_reasons(
        plan=MRK,
        commitment=commitment,
        candidate_policy_evidence=_evidence("MRK", "dynamic_candidate"),
        equity=PROD_EQUITY,
        cash=PROD_CASH,
        buying_power=PROD_BUYING_POWER,
    ) == ()


def test_claim_gate_raises_a_typed_policy_block_for_the_prod_case() -> None:
    row = {
        "checkpoint_equity": PROD_EQUITY,
        "checkpoint_cash": PROD_CASH,
        "checkpoint_buying_power": PROD_BUYING_POWER,
    }
    with pytest.raises(PortfolioPolicyClaimBlocked) as blocked:
        _validate_portfolio_claim(
            row,  # type: ignore[arg-type]
            AMD,
            _prod_commitment(),
            candidate_policy_evidence=_evidence("AMD", "core_technology"),
        )
    assert isinstance(blocked.value, PersistenceConflict)
    assert blocked.value.reason_codes == ("PORTFOLIO_BUCKET_CONCENTRATION_LIMIT",)
    # Corrupt account facts remain an ordinary fail-closed conflict.
    with pytest.raises(PersistenceConflict) as conflict:
        _validate_portfolio_claim(
            {**row, "checkpoint_cash": "corrupt"},  # type: ignore[arg-type]
            MRK,
            _prod_commitment(),
            candidate_policy_evidence=_evidence("MRK", "dynamic_candidate"),
        )
    assert not isinstance(conflict.value, PortfolioPolicyClaimBlocked)


def test_candidate_gate_applies_the_claim_policy_to_the_prod_case() -> None:
    # Before the fix the candidate gate ignored the portfolio policy.
    unchecked = _context(AMD, with_policy=False).inputs_for_candidate(plan=AMD, now=NOW)
    assert unchecked is not None and unchecked.exposure_eligible is True

    inputs = _context(AMD).inputs_for_candidate(plan=AMD, now=NOW)
    assert inputs is not None
    assert inputs.exposure_eligible is False
    assert inputs.portfolio_policy_reasons == ("PORTFOLIO_BUCKET_CONCENTRATION_LIMIT",)
    assert inputs.portfolio_policy_reasons == entry_portfolio_policy_reasons(
        plan=AMD,
        commitment=_prod_commitment(),
        candidate_policy_evidence=_evidence("AMD", "core_technology"),
    )
    allowed = _context(MRK).inputs_for_candidate(plan=MRK, now=NOW)
    assert allowed is not None and allowed.exposure_eligible is True
    assert allowed.portfolio_commitment == _prod_commitment()


def test_policy_blocked_plans_are_skipped_for_a_compliant_plan() -> None:
    repository = FakeRepository()
    repository.pending = (_pending(AMD), _pending(FTNT), _pending(MRK))
    result = PostgresPendingPlanInputSource(
        repository=repository, context=PerPlanContext(),  # type: ignore[arg-type]
    ).inputs_for_cycle(now=NOW)

    assert result is not None
    assert result.candidate_plan == MRK
    assert result.exposure_eligible is True


def test_only_policy_blocked_plans_give_a_healthy_gate_block_without_claim() -> None:
    repository = FakeRepository()
    repository.pending = (_pending(AMD), _pending(FTNT))
    source = PostgresPendingPlanInputSource(
        repository=repository, context=PerPlanContext(),  # type: ignore[arg-type]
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


@pytest.mark.parametrize("prod_commitment", (True, False))
def test_preflight_applies_the_full_claim_rules_to_the_checkpoint_account(
    prod_commitment: bool,
) -> None:
    commitment = (
        _prod_commitment()
        if prod_commitment
        else PortfolioCommitment(
            PORTFOLIO_ID, {}, 0, (), (), (), Decimal("0"), Decimal("0"), True,
            PORTFOLIO_COMMITMENT_HASH,
        )
    )
    evidence = _evidence("MRK", "dynamic_candidate")
    inputs = _inputs(MRK, portfolio_commitment=commitment, candidate_policy_evidence=evidence)
    repository = FakeRepository()

    result = PostgresPaperPreflightAdapter(
        repository=repository,
        bootstrap=PaperBootstrapWorkflow(FakeBootstrapBroker()),
        inputs=FixedInputs(inputs),
    ).run_preflight(now=NOW)

    account = _account()
    claim_reasons = entry_portfolio_claim_reasons(
        plan=MRK,
        commitment=commitment,
        candidate_policy_evidence=evidence,
        equity=account.equity,
        cash=account.cash,
        buying_power=account.non_marginable_buying_power,
    )
    # The checkpoint records exactly these account facts and the claim reads
    # them back; the preflight gate equals the claim gate on the same inputs.
    assert repository.checkpoint_draft is not None
    assert repository.checkpoint_draft.equity == account.equity
    assert result.exposure_eligible is (claim_reasons == ())
    assert bool(claim_reasons) is prod_commitment  # 20000 equity cannot hold prod risk


def _claim_adapter(error: Exception) -> PostgresTriggeredClaimAdapter:
    class RaisingRepository(FakeRepository):
        def claim_triggered_entry_intent(self, **values: object) -> None:  # type: ignore[override]
            self.events.append("claim-triggered")
            raise error

    return PostgresTriggeredClaimAdapter(
        repository=RaisingRepository(), quote_source=FixedQuoteSource(), clock=lambda: NOW,
    )


def _claim_next(adapter: PostgresTriggeredClaimAdapter) -> object:
    return adapter.claim_next(
        now=NOW,
        submission_enabled=True,
        account=_account(),
        checkpoint_id=CHECKPOINT_ID,
        known_terminal_recent_orders_snapshot_hash=KNOWN_ORDERS_HASH,
        recent_order_semantic_snapshot_hash=RECENT_SEMANTIC_HASH,
        known_open_orders_snapshot_hash=KNOWN_OPEN_ORDERS_HASH,
        portfolio_commitment_snapshot_hash=PORTFOLIO_COMMITMENT_HASH,
        candidate_plan=_plan(),
        gates=_gates(),
        approval=ExecutionApproval(ApprovalStatus.NOT_REQUIRED),
        regular_session_open=True,
    )


def test_claim_time_policy_block_becomes_an_entry_gate_block() -> None:
    blocked = PortfolioPolicyClaimBlocked(("PORTFOLIO_BUCKET_CONCENTRATION_LIMIT",))
    with pytest.raises(EntryClaimGateBlocked) as gate:
        _claim_next(_claim_adapter(blocked))
    assert gate.value.reason_codes == (
        "PLAN_CONTEXT_GATES_BLOCKED",
        "PORTFOLIO_BUCKET_CONCENTRATION_LIMIT",
    )


def test_other_claim_conflicts_still_propagate_fail_closed() -> None:
    conflict = PersistenceConflict("Claim returned a different broker checkpoint.")
    with pytest.raises(PersistenceConflict) as raised:
        _claim_next(_claim_adapter(conflict))
    assert raised.value is conflict


class RaisingClaims(FakeClaims):
    def __init__(self, events: list[str], error: Exception) -> None:
        super().__init__(events)
        self.error = error

    def claim_next(self, **values: object) -> None:  # type: ignore[override]
        self.events.append("claim")
        raise self.error


def _cycle(error: Exception) -> tuple[list[str], object]:
    events: list[str] = []
    runtime, _ = _runtime(events)
    runtime = replace(runtime, claims=RaisingClaims(events, error))
    report = run_worker_cycle(
        settings=_settings(provider=True, paper=True),
        factory=FakeFactory(paper=runtime),
        now=NOW,
    )
    return events, report


def test_claim_gate_block_completes_the_cycle_without_claim_or_order() -> None:
    events, report = _cycle(EntryClaimGateBlocked(("PLAN_CONTEXT_GATES_BLOCKED",)))

    assert events == ["recovery", "exit-recovery", "preflight", "recovery", "claim"]
    assert report.status == WorkerCycleStatus.BLOCKED  # type: ignore[attr-defined]
    assert report.reason_codes == ("EXPOSURE_INELIGIBLE",)  # type: ignore[attr-defined]
    assert report.claimed_new_intent is False  # type: ignore[attr-defined]
    assert report.submission_attempted is False  # type: ignore[attr-defined]


def test_other_claim_conflict_still_fails_the_cycle_closed() -> None:
    events, report = _cycle(PersistenceConflict("Triggered ENTRY replay changed."))

    assert events == ["recovery", "exit-recovery", "preflight", "recovery", "claim"]
    assert report.status == WorkerCycleStatus.FAILED_CLOSED  # type: ignore[attr-defined]
    assert report.reason_codes == ("WORKER_CYCLE_FAILED",)  # type: ignore[attr-defined]
