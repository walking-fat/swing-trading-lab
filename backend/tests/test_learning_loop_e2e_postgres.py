"""End-to-end Paper learning loop on real PostgreSQL (docs/18 T5 acceptance).

advisor report -> hypothesis (stub LLM) -> governance-v5 trial -> Shadow
nomination -> prospective Shadow assessment -> auto-promotion -> envelope
rollback -> hard freeze, plus IMMEDIATE activation mail content. No broker,
no network, no Live authority. The trial row is seeded in the exact shape the
replay writes (a real replay needs 756 sessions of bars for 100 symbols).
"""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from swing_trading_assistant.config import Settings
from swing_trading_assistant.notifier import PostgresNotificationRepository
from swing_trading_assistant.persistence.paper_execution import (
    PostgresPaperExecutionRepository,
    _hydrate_paper_trade_plan,
    canonical_json,
)
from swing_trading_assistant.planning.champion import plan_snapshot
from swing_trading_assistant.portfolio_policy import LEGACY_12_SLOT_POLICY
from swing_trading_assistant.strategy import paper_autopilot
from swing_trading_assistant.strategy import promotion as strategy_promotion
from swing_trading_assistant.strategy.champion_v1 import DEFAULT_PARAMETERS
from swing_trading_assistant.strategy.champion_v1.identity import (
    CODE_HASH,
    PARAMETER_HASH,
    STRATEGY_ID,
    STRATEGY_VERSION,
)
from swing_trading_assistant.strategy.governance import (
    PostgresHypothesisRepository,
    run_hypothesis_cycle,
)
from swing_trading_assistant.strategy.hypothesis import (
    HypothesisInput,
    ParameterChange,
    StrategyHypothesis,
)
from swing_trading_assistant.strategy.promotion import PostgresPaperStrategyGovernor
from swing_trading_assistant.strategy.shadow_challenger import (
    PRODUCTION_PLANNING_POLICY_HASH,
    PRODUCTION_RISK_ENVELOPE_HASH,
    FrozenShadowProgram,
    ShadowCohort,
    ShadowEquityPoint,
    ShadowNomination,
    ShadowOutcome,
    ShadowPromotionContext,
    assess_shadow_promotion,
)
from swing_trading_assistant.strategy.shadow_repository import (
    PostgresShadowChallengerRepository,
    QualifiedShadowPromotion,
)
from swing_trading_assistant.strategy.trials import EVALUATOR_VERSION

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1", reason="requires isolated PostgreSQL"
)

T0 = datetime(2051, 3, 3, 21, tzinfo=UTC)  # report / nomination freeze
CHALLENGER = DEFAULT_PARAMETERS.from_mapping(
    {**DEFAULT_PARAMETERS.as_json_value(), "pullback_depth_max": "0.12"}
)
THESIS = "Wider pullbacks add setups without lowering average R."


class _StubLLM:
    def __init__(self) -> None:
        self.inputs: list[HypothesisInput] = []

    def propose(self, source: HypothesisInput) -> StrategyHypothesis:
        self.inputs.append(source)
        return StrategyHypothesis(
            schema_version="1.0",
            family="trend_pullback_v1",
            base_strategy_id=source.base_strategy_id,
            base_strategy_version=source.base_strategy_version,
            base_parameter_hash=source.base_parameter_hash,
            thesis=THESIS,
            evidence_references=("closed_trade_attribution",),
            changes=(ParameterChange("pullback_depth_max", "0.10", "0.12", "More setups."),),
            parameters=CHALLENGER,
            expected_effect="More trades at similar R.",
            falsification_criteria=("Average R below base.",),
            known_risks=("Deeper pullbacks may fail.",),
            response_id="resp_e2e",
            model="stub-model",
            input_tokens=10,
            output_tokens=20,
        )


def _settings() -> Settings:
    return Settings.from_env(
        {
            "OPENAI_API_KEY": "configured",
            "OPENAI_RESEARCH_ENABLED": "true",
            "ADVISOR_ANALYSIS_ENABLED": "true",
            "STRATEGY_HYPOTHESIS_ENABLED": "true",
        }
    )


def _seed_baseline(connection: Any) -> uuid.UUID:
    baseline_id = uuid.uuid4()
    connection.execute(
        text(
            "INSERT INTO strategy_versions (id, strategy_id, version, parameter_hash, "
            "code_hash, status, activated_at) VALUES (:id, :sid, :version, :hash, :code, "
            "'ACTIVE', :at)"
        ),
        {"id": baseline_id, "sid": STRATEGY_ID, "version": STRATEGY_VERSION,
         "hash": PARAMETER_HASH, "code": CODE_HASH, "at": T0 - timedelta(days=30)},
    )
    connection.execute(
        text(
            "INSERT INTO strategy_parameter_sets (id, strategy_version_id, "
            "source_hypothesis_id, schema_version, family, parameter_hash, parameters, "
            "created_at) VALUES (:id, :version_id, NULL, 'trend-pullback-parameters-v1', "
            "'trend_pullback_v1', :hash, CAST(:parameters AS jsonb), :at)"
        ),
        {"id": uuid.uuid4(), "version_id": baseline_id, "hash": PARAMETER_HASH,
         "parameters": json.dumps(DEFAULT_PARAMETERS.as_json_value()),
         "at": T0 - timedelta(days=30)},
    )
    connection.execute(
        text(
            "INSERT INTO paper_strategy_activation_events (id, strategy_version_id, "
            "prior_strategy_version_id, trial_id, action, reason_codes, idempotency_key, "
            "paper_authority, live_authority, occurred_at) VALUES (:id, :version_id, NULL, "
            "NULL, 'BASELINE', '[\"E2E_BASELINE\"]'::jsonb, :key, true, false, :at)"
        ),
        {"id": uuid.uuid4(), "version_id": baseline_id, "key": f"e2e-baseline:{baseline_id}",
         "at": T0 - timedelta(days=30)},
    )
    return baseline_id


def _seed_report(connection: Any) -> uuid.UUID:
    report_id = uuid.uuid4()
    connection.execute(
        text(
            "INSERT INTO advisor_reports (id, signal_session, as_of, strategy_id, "
            "strategy_version, model, reasoning_effort, prompt_version, source_set_hash, "
            "report_hash, response_id, report, input_tokens, output_tokens, created_at) "
            "VALUES (:id, :session, :at, :sid, :version, 'stub-model', 'medium', "
            "'e2e-advisor-v1', :sset, :rhash, :resp, CAST(:report AS jsonb), 1, 1, :at)"
        ),
        {
            "id": report_id, "session": T0.date(), "at": T0, "sid": STRATEGY_ID,
            "version": STRATEGY_VERSION, "sset": "b" * 64, "rhash": "c" * 64,
            "resp": f"e2e-report-{report_id}",
            "report": json.dumps({"sample_sufficient_for_strategy_change": True,
                                  "summary": "E2E advisor report."}),
        },
    )
    return report_id


def _seed_v5_trial(connection: Any, hypothesis_id: uuid.UUID) -> tuple[uuid.UUID, str, dict]:
    """Prod-shaped weekly-research trial: only evidence-volume blockers."""
    codes = ["BOUNDED_RESEARCH_REPLAY_NON_PROMOTABLE", "INSUFFICIENT_TOTAL_REPLAY_TRADES"]
    metrics = {
        "evaluator_version": EVALUATOR_VERSION,
        "base_parameter_hash": PARAMETER_HASH,
        "challenger_parameter_hash": CHALLENGER.parameter_hash,
        "decision": {"status": "INCOMPLETE", "promotable": False, "reason_codes": codes},
        "governance": {"evidence_mode": "BOUNDED_RESEARCH_REPLAY"},
        "challenger": {"all_periods": {"trades": 25, "average_r": "0.21",
                                       "maximum_drawdown": "0.012"}},
        "base": {"all_periods": {"trades": 22, "average_r": "0.12",
                                 "maximum_drawdown": "0.015"}},
    }
    trial_id = uuid.uuid4()
    trial_hash = hashlib.sha256(f"e2e-trial:{trial_id}".encode()).hexdigest()
    connection.execute(
        text(
            "INSERT INTO strategy_trials (id, hypothesis_id, evaluator_version, data_cutoff, "
            "source_set_hash, trial_hash, status, reason_codes, metrics, promotable, "
            "complete, created_at) VALUES (:id, :hypothesis, :evaluator, :cutoff, :sset, "
            ":hash, 'INCOMPLETE', CAST(:codes AS jsonb), CAST(:metrics AS jsonb), false, "
            "true, :at)"
        ),
        {"id": trial_id, "hypothesis": hypothesis_id, "evaluator": EVALUATOR_VERSION,
         "cutoff": T0.date(), "sset": "e" * 64, "hash": trial_hash,
         "codes": json.dumps(codes), "metrics": json.dumps(metrics),
         "at": T0 + timedelta(minutes=5)},
    )
    return trial_id, trial_hash, metrics


def _nomination(hypothesis_id: uuid.UUID, trial_id: uuid.UUID, trial_hash: str,
                metrics: dict) -> ShadowNomination:
    return ShadowNomination(
        hypothesis_id=hypothesis_id,
        source_trial_id=trial_id,
        strategy_id=STRATEGY_ID,
        active_strategy_version=STRATEGY_VERSION,
        active_parameter_hash=PARAMETER_HASH,
        challenger_parameters=CHALLENGER.as_json_value(),
        source_evaluator_version=EVALUATOR_VERSION,
        source_status="INCOMPLETE",
        source_complete=True,
        source_promotable=False,
        source_reason_codes=tuple(metrics["decision"]["reason_codes"]),
        source_metrics=metrics,
        risk_envelope_hash=PRODUCTION_RISK_ENVELOPE_HASH,
        universe_release_hash="1" * 64,
        market_calendar_hash="2" * 64,
        planning_policy_hash=PRODUCTION_PLANNING_POLICY_HASH,
        historical_evidence_hash=trial_hash,
        initial_checkpoint_hash="5" * 64,
        initial_equity=Decimal("100000"),
        initial_cash=Decimal("100000"),
        initial_buying_power=Decimal("100000"),
        next_market_session=date(2051, 3, 4),
        holdout_planning_ends_on=date(2051, 3, 24),
        frozen_at=T0 + timedelta(minutes=10),
    )


def _qualifying_assessment(program: FrozenShadowProgram, cutoff: datetime):
    def outcomes(cohort: ShadowCohort, count: int, value: str) -> tuple[ShadowOutcome, ...]:
        return tuple(
            ShadowOutcome(
                plan_id=uuid.uuid5(uuid.NAMESPACE_URL, f"e2e:{cohort}:{index}"),
                program_id=program.id,
                program_hash=program.program_hash,
                cohort=cohort,
                parameter_hash=(program.base_parameter_hash if cohort is ShadowCohort.BASE
                                else program.challenger_parameter_hash),
                plan_decision_hash=hashlib.sha256(f"plan:{cohort}:{index}".encode()).hexdigest(),
                entry_at=program.frozen_at + timedelta(days=1 + index),
                exit_at=program.frozen_at + timedelta(days=1 + index, hours=2),
                exit_session=date(2051, 3, 4) + timedelta(days=index % 6),
                realized_r=Decimal(value),
                gross_return=Decimal(value) / 10,
                maximum_drawdown_r=Decimal("0"),
                source_observation_hashes=(
                    hashlib.sha256(f"obs:{cohort}:{index}".encode()).hexdigest(),),
            )
            for index in range(count)
        )

    def curve(cohort: ShadowCohort, ending: str) -> tuple[ShadowEquityPoint, ...]:
        return (
            ShadowEquityPoint(program.frozen_at, program.initial_equity,
                              program.initial_checkpoint_hash),
            ShadowEquityPoint(cutoff, Decimal(ending),
                              hashlib.sha256(f"curve:{cohort}".encode()).hexdigest()),
        )

    # Autopilot v2 bar: >= 250 Challenger trades, avg R >= Base + 0.10, not
    # below holding QQQ over the window (docs/19 section 6).
    rows = (*outcomes(ShadowCohort.BASE, 10, "0.3"), *outcomes(ShadowCohort.CHALLENGER, 250, "0.5"))
    sessions = tuple(date(2051, 3, 4) + timedelta(days=i) for i in range(15))
    context = ShadowPromotionContext(
        holdout_sessions=15,
        expected_base_plan_ids=tuple(item.plan_id for item in rows[:10]),
        expected_challenger_plan_ids=tuple(item.plan_id for item in rows[10:]),
        expected_outcome_plan_ids=tuple(item.plan_id for item in rows),
        terminal_plan_ids=tuple(item.plan_id for item in rows),
        incomplete_plan_ids=(),
        complete_session_dates=sessions,
        expected_session_dates=sessions,
        universe_release_hashes=tuple("1" * 64 for _ in sessions),
        market_calendar_hash=program.market_calendar_hash,
        planning_policy_hash=program.planning_policy_hash,
        risk_envelope_hash=program.risk_envelope_hash,
        current_risk_envelope_hash=program.risk_envelope_hash,
        checkpoint_status="CLEAR",
        checkpoint_observed_at=cutoff - timedelta(minutes=1),
        real_paper_open_positions=0,
        real_paper_nonterminal_entries=0,
        circuit_breaker_open=False,
        base_equity_curve=curve(ShadowCohort.BASE, "100300"),
        challenger_equity_curve=curve(ShadowCohort.CHALLENGER, "100600"),
        core_only_return=Decimal("0.005"),
    )
    return assess_shadow_promotion(program=program, outcomes=rows, context=context, now=cutoff)


def _observe_equity(connection: Any, portfolio_id: uuid.UUID, equity: str, at: datetime) -> None:
    connection.execute(
        text(
            "INSERT INTO paper_account_observations (id, portfolio_id, broker, is_complete, "
            "cash, equity, non_marginable_buying_power, trading_blocked, account_blocked, "
            "trade_suspended_by_user, broker_observed_at, ingested_at, content_hash) VALUES "
            "(:id, :portfolio, 'ALPACA_PAPER', true, :equity, :equity, :equity, false, false, "
            "false, :at, :at, :hash)"
        ),
        {"id": uuid.uuid4(), "portfolio": portfolio_id, "equity": Decimal(equity), "at": at,
         "hash": hashlib.sha256(f"{equity}:{at.isoformat()}".encode()).hexdigest()},
    )


def _promote(
    connection: Any, factory: Any, monkeypatch: pytest.MonkeyPatch,
) -> tuple[PostgresPaperStrategyGovernor, uuid.UUID, uuid.UUID, datetime]:
    """Steps 1-5: advisor report -> hypothesis -> trial -> Shadow -> auto-promotion."""
    portfolio_id = PostgresPaperExecutionRepository(factory).ensure_champion_portfolio(
        created_at=T0 - timedelta(days=30))
    baseline_id = _seed_baseline(connection)
    _seed_report(connection)

    # 1. advisor report -> hypothesis (stub LLM), weekly research budget.
    llm = _StubLLM()
    cycle = run_hypothesis_cycle(
        settings=_settings(), repository=PostgresHypothesisRepository(factory),
        client=llm, now=T0 + timedelta(minutes=1),
    )
    assert cycle.status == "COMPLETE", cycle.reason_codes
    assert cycle.hypothesis_created
    evidence = llm.inputs[0].evidence
    assert evidence["closed_trade_attribution"]["columns"][6] == "realized_r"
    assert evidence["learning_health"]["research_cadence"]["closed_trade_gate"] == (
        "PROMOTION_ONLY")
    hypothesis_id = connection.execute(
        text("SELECT id FROM strategy_hypotheses WHERE hypothesis->>'thesis' = :t"),
        {"t": THESIS},
    ).scalar_one()

    # 2. governance-v5 trial blocked only by evidence volume.
    trial_id, trial_hash, metrics = _seed_v5_trial(connection, hypothesis_id)

    # 3. Shadow nomination of the v5 trial (previously a dead path).
    shadow = PostgresShadowChallengerRepository(factory)
    program = shadow.nominate_program(_nomination(hypothesis_id, trial_id, trial_hash,
                                                  metrics))
    assert program is not None

    # 4. prospective Shadow assessment qualifies under the envelope.
    cutoff = program.frozen_at + timedelta(days=21)
    assessment = _qualifying_assessment(program, cutoff)
    assert assessment.status == "QUALIFIED", assessment.reason_codes
    assert shadow.persist_assessment(assessment)
    qualified = QualifiedShadowPromotion(
        program=program,
        assessment_id=uuid.uuid5(uuid.NAMESPACE_URL, assessment.evidence_hash),
        assessment=assessment,
        source_trial_id=trial_id,
        hypothesis_id=hypothesis_id,
    )

    class _Source:
        def __init__(self) -> None:
            self.value: QualifiedShadowPromotion | None = qualified

        def qualified_for_promotion(self, *, session, active, now):  # noqa: ANN001
            value, self.value = self.value, None
            return value

    # Flat-only switching is the existing safety gate (generic contract
    # preservation is T6); it is satisfied here by construction.
    monkeypatch.setattr(strategy_promotion, "_switch_safety_reasons",
                        lambda session, now: ())
    governor = PostgresPaperStrategyGovernor(factory, shadow_repository=_Source())

    # 5. auto-promotion (no owner approval). T12: promotion needs drawdown evidence.
    _observe_equity(connection, portfolio_id, "100000", cutoff)
    promoted_at = cutoff + timedelta(minutes=5)
    promoted = governor.reconcile(now=promoted_at)
    assert promoted.action == "PROMOTED", promoted.reason_codes
    return governor, portfolio_id, baseline_id, promoted_at


def test_advisor_to_promotion_freeze_and_hard_freeze(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = create_engine(os.environ["DATABASE_URL"], pool_pre_ping=True)
    assert engine.url.database.startswith("swing_ui_positions_")
    connection = engine.connect()
    outer = connection.begin()
    factory = sessionmaker(bind=connection, class_=Session, expire_on_commit=False,
                           join_transaction_mode="create_savepoint")
    try:
        governor, portfolio_id, baseline_id, promoted_at = _promote(
            connection, factory, monkeypatch)

        # 6. envelope breach: Paper equity down > 8% since promotion freezes it.
        _observe_equity(connection, portfolio_id, "100000", promoted_at + timedelta(minutes=1))
        _observe_equity(connection, portfolio_id, "91000", promoted_at + timedelta(minutes=2))
        frozen = governor.reconcile(now=promoted_at + timedelta(minutes=3))
        assert frozen.action == "FROZEN"
        assert frozen.reason_codes == (paper_autopilot.ROLLBACK_EQUITY_REASON,)
        # W-27: no automatic rollback; it waits for the owner's re-activation.
        waiting = governor.reconcile(now=promoted_at + timedelta(minutes=4))
        assert (waiting.status, waiting.action, waiting.reason_codes) == (
            "DEFERRED", "FROZEN", (strategy_promotion.FROZEN_AWAITING_OWNER_REACTIVATION,))
        active = strategy_promotion._latest_activation(factory())
        assert active is not None and active["action"] == "FROZEN"
        assert active["strategy_version_id"] != baseline_id

        # 7. hard freeze: account > 15% below its peak; never auto-unfreezes.
        _observe_equity(connection, portfolio_id, "84000", promoted_at + timedelta(minutes=5))
        hard = governor.reconcile(now=promoted_at + timedelta(minutes=6))
        assert hard.action == "FROZEN"
        assert hard.reason_codes == (paper_autopilot.HARD_FREEZE_REASON,)
        held = governor.reconcile(now=promoted_at + timedelta(minutes=7))
        assert (held.status, held.action) == ("DEFERRED", "FROZEN")
        assert held.reason_codes == (paper_autopilot.HARD_FREEZE_REASON,)

        assert connection.execute(text(
            "SELECT count(*) FROM paper_strategy_activation_events WHERE live_authority"
        )).scalar_one() == 0

        assert connection.execute(text(
            "SELECT count(*) FROM paper_strategy_activation_events WHERE action = 'ROLLED_BACK'"
        )).scalar_one() == 0

        # 8. every promotion/freeze -> IMMEDIATE mail with thesis and diff.
        notifications = PostgresNotificationRepository(factory)
        assert notifications.enqueue_strategy_activation_events(
            recipient_hash="0" * 64, not_before=promoted_at,
            now=promoted_at + timedelta(minutes=8),
        ) == 3
        bodies = [row[0] for row in connection.execute(text(
            "SELECT body FROM notification_outbox WHERE source_type='PAPER_STRATEGY_ACTIVATION' "
            "ORDER BY created_at, id"))]
        promotion_body = next(body for body in bodies if "(PROMOTED," in body)
        assert "Why: " + " ".join(THESIS.split())[:200] in promotion_body
        assert "pullback_depth_max 0.10->0.12" in promotion_body
        assert "shadow: trades 250" in promotion_body
        assert "Bar: paper-auto-promotion-v2" in promotion_body
        assert "variants tried since last promotion: 1 (Bonferroni 0.05/1 = 0.0500)" in (
            promotion_body)
        assert "core-only QQQ +0.5% vs challenger +0.6%" in promotion_body
        assert all(len(body.splitlines()) <= 8 for body in bodies)
    finally:
        outer.rollback()
        connection.close()
        engine.dispose()


def test_frozen_release_hard_freezes_instead_of_rolling_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """NB4: account drawdown > 15% from peak is checked before any rollback."""
    engine = create_engine(os.environ["DATABASE_URL"], pool_pre_ping=True)
    assert engine.url.database.startswith("swing_ui_positions_")
    connection = engine.connect()
    outer = connection.begin()
    factory = sessionmaker(bind=connection, class_=Session, expire_on_commit=False,
                           join_transaction_mode="create_savepoint")
    try:
        governor, portfolio_id, baseline_id, promoted_at = _promote(
            connection, factory, monkeypatch)
        # Envelope freeze (non-hard) at -9%.
        _observe_equity(connection, portfolio_id, "100000", promoted_at + timedelta(minutes=1))
        _observe_equity(connection, portfolio_id, "91000", promoted_at + timedelta(minutes=2))
        frozen = governor.reconcile(now=promoted_at + timedelta(minutes=3))
        assert frozen.action == "FROZEN"
        assert frozen.reason_codes == (paper_autopilot.ROLLBACK_EQUITY_REASON,)
        # Before the next cycle can roll back, the account falls > 15% below peak.
        _observe_equity(connection, portfolio_id, "84000", promoted_at + timedelta(minutes=4))
        hard = governor.reconcile(now=promoted_at + timedelta(minutes=5))
        assert (hard.action, hard.reason_codes) == ("FROZEN", (paper_autopilot.HARD_FREEZE_REASON,))
        held = governor.reconcile(now=promoted_at + timedelta(minutes=6))
        assert (held.status, held.action) == ("DEFERRED", "FROZEN")
        assert connection.execute(text(
            "SELECT count(*) FROM paper_strategy_activation_events WHERE action = 'ROLLED_BACK'"
        )).scalar_one() == 0
        active = strategy_promotion._latest_activation(factory())
        assert active is not None and active["action"] == "FROZEN"
        assert active["strategy_version_id"] != baseline_id
    finally:
        outer.rollback()
        connection.close()
        engine.dispose()


def test_legacy_open_plan_keeps_fixed_10_and_legacy_sizing() -> None:
    from test_paper_worker_runtime import _plan

    legacy = _plan("champion-paper-research-12-v1")
    current = _plan()
    assert legacy.exit_lifecycle.exit_policy == "fixed-10-v1"
    legacy_fraction = LEGACY_12_SLOT_POLICY.per_trade_risk_fraction
    assert legacy.risk_budget == legacy.portfolio_equity * legacy_fraction
    assert current.quantity > legacy.quantity
    snapshot = json.loads(canonical_json(plan_snapshot(legacy)))
    hydrated = _hydrate_paper_trade_plan(
        {**snapshot, "decision_snapshot": snapshot}  # type: ignore[arg-type]
    )
    assert hydrated.portfolio_policy_version == "champion-paper-research-12-v1"
    assert hydrated.exit_lifecycle.exit_policy == "fixed-10-v1"
    assert hydrated.quantity == legacy.quantity
    assert replace(hydrated, state=legacy.state).decision_hash == legacy.decision_hash
