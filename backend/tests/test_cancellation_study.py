from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from test_shadow_challenger import NOW, _observation, _shadow_plan

from swing_trading_assistant.strategy.cancellation_study import (
    CancellationStudyManifest,
    CancellationStudyPlan,
    apply_cancellation_study_observation,
    study_portfolio_seed,
    study_reference_plan,
)
from swing_trading_assistant.strategy.shadow_challenger import (
    ShadowCohort,
    ShadowLifecycle,
    ShadowPlanState,
    apply_shadow_observation,
)


def _plan(cohort: ShadowCohort = ShadowCohort.CHALLENGER) -> CancellationStudyPlan:
    old = _shadow_plan()
    manifest = CancellationStudyManifest(
        id=uuid4(),
        frozen_at=NOW - timedelta(days=2),
        strategy_id=old.paper_plan.strategy_id,
        strategy_version=old.paper_plan.strategy_version,
        expected_sessions=tuple(date(2026, 9, 8) + timedelta(days=i) for i in range(15)),
        market_calendar_hash="a" * 64,
        planning_policy_hash="b" * 64,
    )
    return CancellationStudyPlan(
        id=uuid4(),
        program=manifest,
        cohort=cohort,
        signal_session=date(2026, 9, 8),
        paper_plan=replace(old.paper_plan, pullback_low=Decimal("98")),
        source_evaluation_id=old.source_evaluation_id,
        source_evaluation_hash=old.source_evaluation_hash,
        portfolio_policy_evidence=old.portfolio_policy_evidence,
        selection_rank=1,
    )


def _observe(
    plan: CancellationStudyPlan, *, last: str = "97", sequence: int = 1, previous: str | None = None
):
    return replace(
        _observation(
            sequence=sequence,
            received_at=NOW + timedelta(seconds=sequence),
            last=last,
            bid=last,
            ask=str(Decimal(last) + Decimal("0.1")),
            previous=previous,
        ),
        shadow_plan_id=plan.id,
        program_hash=plan.program.program_hash,
        cohort=plan.cohort,
        parameter_hash=plan.parameter_hash,
    )


def test_only_baseline_cancels_between_floors_and_challenger_keeps_observing():
    challenger = _plan()
    baseline = replace(challenger, id=uuid4(), cohort=ShadowCohort.BASE)
    original = challenger.paper_plan
    base = apply_cancellation_study_observation(
        plan=baseline,
        lifecycle=ShadowLifecycle(),
        observation=_observe(baseline),
        holding_session=0,
    )
    observation = _observe(challenger)
    alternative = apply_cancellation_study_observation(
        plan=challenger, lifecycle=ShadowLifecycle(), observation=observation, holding_session=0
    )
    assert base.state is ShadowPlanState.CANCELED
    assert alternative.state is ShadowPlanState.WAITING
    later = _observe(challenger, last="100", sequence=2, previous=observation.observation_hash)
    alternative = apply_cancellation_study_observation(
        plan=challenger, lifecycle=alternative, observation=later, holding_session=0
    )
    assert alternative.state is ShadowPlanState.ENTRY_PENDING
    assert alternative.entry_price is None  # Eligibility is not a fabricated fill.
    assert challenger.paper_plan == original
    assert not challenger.paper_authority and not challenger.live_authority


@pytest.mark.parametrize(
    "last,expected", [("95", ShadowPlanState.CANCELED), ("103", ShadowPlanState.CANCELED)]
)
def test_other_price_boundaries_still_cancel(last, expected):
    plan = _plan()
    assert (
        apply_cancellation_study_observation(
            plan=plan,
            lifecycle=ShadowLifecycle(),
            observation=_observe(plan, last=last),
            holding_session=0,
        ).state
        is expected
    )


def test_missing_health_or_ordering_is_not_a_fill():
    plan = _plan()
    observation = replace(_observe(plan, last="100"), worker_healthy=False)
    assert (
        apply_cancellation_study_observation(
            plan=plan, lifecycle=ShadowLifecycle(), observation=observation, holding_session=0
        ).state
        is ShadowPlanState.INCOMPLETE
    )
    observation = _observe(plan, last="100", sequence=2, previous="d" * 64)
    assert (
        apply_cancellation_study_observation(
            plan=plan, lifecycle=ShadowLifecycle(), observation=observation, holding_session=0
        ).state
        is ShadowPlanState.INCOMPLETE
    )


def test_arbitrary_or_promotion_trial_override_rejected():
    plan = _plan()
    with pytest.raises(ValueError, match="only the prefill"):
        apply_shadow_observation(
            plan=plan,
            lifecycle=ShadowLifecycle(),
            observation=_observe(plan),
            holding_session=0,
            research_entry_plan=replace(plan.paper_plan, maximum_entry=Decimal("999")),
        )
    qualified = _shadow_plan()
    with pytest.raises(ValueError, match="only the prefill"):
        apply_shadow_observation(
            plan=qualified,
            lifecycle=ShadowLifecycle(),
            observation=_observe(plan),
            holding_session=0,
            research_entry_plan=replace(
                qualified.paper_plan, pullback_low=qualified.paper_plan.initial_stop
            ),
        )


def test_branch_cash_retains_unknown_and_releases_canceled_reservation():
    plan = _plan()
    pending = study_portfolio_seed(((plan, ShadowLifecycle()),))
    unknown = study_portfolio_seed(((plan, ShadowLifecycle(state=ShadowPlanState.INCOMPLETE)),))
    canceled = study_portfolio_seed(((plan, ShadowLifecycle(state=ShadowPlanState.CANCELED)),))
    assert pending == unknown
    assert pending.available_cash == Decimal("98980")
    assert canceled.available_cash == Decimal("100000")
    with pytest.raises(ValueError, match="mix branches"):
        study_portfolio_seed(
            (
                (plan, ShadowLifecycle()),
                (replace(plan, id=uuid4(), cohort=ShadowCohort.BASE), ShadowLifecycle()),
            )
        )


def test_expected_sessions_cannot_shrink_or_slide():
    plan = _plan()
    with pytest.raises(ValueError, match="exactly 15"):
        replace(plan.program, expected_sessions=plan.program.expected_sessions[:14])
    with pytest.raises(ValueError, match="prospective"):
        replace(plan, signal_session=date(2026, 10, 30))


@pytest.mark.parametrize("kind", ["stale", "wide", "expired"])
def test_other_admission_rules_are_unchanged(kind):
    plan = _plan()
    observation = _observe(plan, last="100")
    if kind == "stale":
        observation = replace(
            observation,
            activation=replace(observation.activation, quote_at=NOW - timedelta(seconds=20)),
        )
    elif kind == "wide":
        observation = replace(
            observation,
            activation=replace(observation.activation, bid=Decimal("99"), ask=Decimal("101")),
        )
    else:
        plan = replace(plan, paper_plan=replace(plan.paper_plan, expires_at=NOW))
    result = apply_cancellation_study_observation(
        plan=plan, lifecycle=ShadowLifecycle(), observation=observation, holding_session=0
    )
    assert result.state is (
        ShadowPlanState.CANCELED if kind == "expired" else ShadowPlanState.WAITING
    )
    assert result.entry_price is None


def test_eligible_does_not_fill_without_complete_postdecision_interval():
    plan = _plan()
    first = _observe(plan, last="100")
    pending = apply_cancellation_study_observation(
        plan=plan, lifecycle=ShadowLifecycle(), observation=first, holding_session=0
    )
    second = _observe(plan, last="100", sequence=2, previous=first.observation_hash)
    result = apply_cancellation_study_observation(
        plan=plan, lifecycle=pending, observation=second, holding_session=0
    )
    assert result.state is ShadowPlanState.INCOMPLETE
    assert result.entry_price is None
    assert "SHADOW_INTERVAL_EXECUTION_EVIDENCE_INCOMPLETE" in result.reason_codes


def test_branch_ledger_uses_remaining_cost_and_realized_cash_separately():
    plan = _plan()
    lifecycle = ShadowLifecycle(
        state=ShadowPlanState.OPEN,
        entry_price=Decimal("102"),
        quantity=10,
        remaining_quantity=5,
        realized_pnl=Decimal("25"),
    )
    seed = study_portfolio_seed(((plan, lifecycle),))
    assert seed.available_cash == Decimal("99515")
    assert seed.committed_notional == Decimal("510")
    assert seed.committed_risk == Decimal("35")
    assert seed.equity == Decimal("100000")  # Fixed reference, never asserted marked NAV.


def test_fixed_reference_uses_production_sizing_and_preserves_nonsizing_fields():
    from swing_trading_assistant.planning.champion import PortfolioSnapshot, size_paper_plan_values

    production = replace(_plan().paper_plan, portfolio_equity=Decimal("20000"), quantity=7)
    reference = study_reference_plan(production)
    values = size_paper_plan_values(
        maximum_entry=production.maximum_entry,
        initial_stop=production.initial_stop,
        regime=production.effective_regime,
        portfolio=PortfolioSnapshot(Decimal("100000"), Decimal("100000")),
    )
    assert reference.quantity == values[3] == 70
    assert reference.sizing_risk_per_share == values[0]
    assert reference.exit_lifecycle == production.exit_lifecycle
    assert reference.pullback_low == production.pullback_low
    assert reference.valid_from == production.valid_from
    assert reference.expires_at == production.expires_at
    assert reference.decision_hash != production.decision_hash
    assert study_reference_plan(production) == reference
    assert production.quantity == 7


def test_legacy_manifest_identity_and_hash_are_unchanged_by_w45():
    # The production shallow-pullback study (closed, 16 pairs) stays decodable
    # and keeps its persisted manifest_hash: no minimum_pairs, no window key.
    from datetime import datetime
    from uuid import NAMESPACE_URL, UUID, uuid5

    sessions = (
        "2026-09-21", "2026-09-22", "2026-09-23", "2026-09-24", "2026-09-25",
        "2026-09-28", "2026-09-29", "2026-09-30", "2026-10-01", "2026-10-02",
        "2026-10-05", "2026-10-06", "2026-10-07", "2026-10-08", "2026-10-09",
    )
    legacy = CancellationStudyManifest(
        id=UUID("9fcfa08c-abc7-5b3e-8ed0-4f11ae2394dd"),
        frozen_at=datetime.fromisoformat("2026-09-21 05:19:24.215420+00:00"),
        strategy_id="champion_trend_pullback",
        strategy_version="research-shallow-pullback-v1",
        expected_sessions=tuple(date.fromisoformat(day) for day in sessions),
        market_calendar_hash="233aa47f395daf2d2ed86372e24e98719938d765dd49399f7ab1a0bd4a733723",
        planning_policy_hash="3009b07b21ebcd997336d720e55fd2bdab7f1c6d3b5f1560b886e2c6002182c2",
    )
    assert legacy.minimum_pairs is None
    assert legacy.program_hash == (
        "a8baf87ff5604778d54957fc3f4bb6d4238776a7a7198cedaecaac9f18b2ed86"
    )
    assert legacy.id == uuid5(
        NAMESPACE_URL, "cancellation-floor-v1:champion_trend_pullback:research-shallow-pullback-v1"
    )


def test_window_identity_includes_first_session_and_fixed_minimum_pairs():
    from swing_trading_assistant.strategy.cancellation_study import (
        MINIMUM_PAIRS_PER_WINDOW,
        study_window_id,
    )

    first = study_window_id("s", "v", date(2026, 12, 14))
    assert first == study_window_id("s", "v", date(2026, 12, 14))
    assert first != study_window_id("s", "v", date(2027, 1, 6))  # A later window can register.
    assert first != study_window_id("s", "v2", date(2026, 12, 14))
    manifest = _plan().program
    stated = replace(manifest, minimum_pairs=MINIMUM_PAIRS_PER_WINDOW)
    assert MINIMUM_PAIRS_PER_WINDOW == 30
    assert stated.program_hash != manifest.program_hash  # The floor is part of the identity.
    assert stated.window_start == manifest.expected_sessions[0]
    for bad in (0, -1, True):
        with pytest.raises(ValueError, match="exactly 15"):
            replace(manifest, minimum_pairs=bad)


@pytest.mark.parametrize(
    ("regime", "admitted", "excluded"),
    # 15-v2 research reference on 100,000: notional cap 15 % (7.5 % in YELLOW),
    # so two shares need a maximum entry of at most 7,500 (3,750 in YELLOW).
    [("GREEN", "7500", "7500.01"), ("YELLOW", "3750", "3750.01")],
)
def test_reference_under_two_shares_is_a_counted_exclusion(regime, admitted, excluded):
    from swing_trading_assistant.strategy.cancellation_study import (
        REFERENCE_UNDER_TWO_SHARES,
        StudyReferenceExcluded,
    )
    from swing_trading_assistant.strategy.champion_v1 import Regime

    base = replace(_plan().paper_plan, effective_regime=Regime(regime))

    def priced(maximum: str):
        top = Decimal(maximum)
        # A tight stop so only the notional cap binds.
        return replace(
            base,
            entry_trigger=top - Decimal("1"),
            maximum_entry=top,
            initial_stop=top - Decimal("2"),
            pullback_low=top - Decimal("1.5"),
        )

    assert study_reference_plan(priced(admitted)).quantity == 2
    with pytest.raises(StudyReferenceExcluded) as caught:
        study_reference_plan(priced(excluded))
    assert caught.value.reason == REFERENCE_UNDER_TWO_SHARES
    assert isinstance(caught.value, ValueError)  # Old callers still fail closed.
