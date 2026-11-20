from __future__ import annotations

import json
import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from threading import Event
from typing import Any
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

import swing_trading_assistant.strategy.promotion as strategy_promotion
from swing_trading_assistant.config import Settings
from swing_trading_assistant.governor import run_governor_cycle, run_governor_loop
from swing_trading_assistant.strategy import paper_autopilot
from swing_trading_assistant.strategy.champion_v1 import DEFAULT_PARAMETERS
from swing_trading_assistant.strategy.promotion import (
    PostgresPaperStrategyGovernor,
    RuntimeAssessment,
    StrategyActivationCycleResult,
    _classify_runtime_evidence,
    _current_champion_calibration_is_valid,
    _optional_challenger_comparison_is_valid,
    _promote,
    _promotion_evidence_mode_is_valid,
    _switch_safety_reasons,
    _valid_trial_ordinal_for_promotion,
    run_strategy_activation_cycle,
)
from swing_trading_assistant.strategy.release import BASELINE_RELEASE
from swing_trading_assistant.strategy.shadow_challenger import (
    PRODUCTION_PLANNING_POLICY_HASH,
    PRODUCTION_RISK_ENVELOPE_HASH,
    SHADOW_EVALUATOR_VERSION,
    SHADOW_SCHEMA_VERSION,
    FrozenShadowProgram,
    ShadowPromotionAssessment,
    shadow_program_id,
    shadow_promotion_link_hash,
)
from swing_trading_assistant.strategy.shadow_repository import QualifiedShadowPromotion
from swing_trading_assistant.strategy.shadow_runtime import ShadowGovernanceCycleResult
from swing_trading_assistant.strategy.trials import EVALUATOR_VERSION, TrialCycleResult

NOW = datetime(2026, 9, 4, 16, tzinfo=UTC)


def _verified_shadow() -> QualifiedShadowPromotion:
    hypothesis_id, trial_id = uuid.uuid4(), uuid.uuid4()
    parameters = replace(DEFAULT_PARAMETERS, pullback_depth_max=Decimal("0.12"))
    program = FrozenShadowProgram(
        id=shadow_program_id(hypothesis_id=hypothesis_id, source_trial_id=trial_id),
        hypothesis_id=hypothesis_id, source_trial_id=trial_id,
        strategy_id="champion_trend_pullback", base_strategy_version="1.3.0",
        base_parameter_hash=DEFAULT_PARAMETERS.parameter_hash,
        challenger_parameter_hash=parameters.parameter_hash,
        challenger_parameters=parameters.as_json_value(),
        risk_envelope_hash=PRODUCTION_RISK_ENVELOPE_HASH,
        universe_release_hash="1" * 64, market_calendar_hash="2" * 64,
        planning_policy_hash=PRODUCTION_PLANNING_POLICY_HASH,
        historical_evidence_hash="3" * 64, initial_checkpoint_hash="4" * 64,
        initial_equity=Decimal("100000"), initial_cash=Decimal("100000"),
        initial_buying_power=Decimal("100000"),
        holdout_started_on=(NOW - timedelta(days=30)).date(),
        holdout_planning_ends_on=(NOW - timedelta(days=15)).date(),
        frozen_at=NOW - timedelta(days=31),
    )
    verdict = ShadowPromotionAssessment(
        status="QUALIFIED", reason_codes=(), promotable=True, complete=True,
        evidence_cutoff=NOW - timedelta(minutes=1), evidence_hash="5" * 64,
        metrics={
            "program_hash": program.program_hash,
            "evaluator_version": SHADOW_EVALUATOR_VERSION,
            "schema_version": SHADOW_SCHEMA_VERSION,
        },
    )
    return QualifiedShadowPromotion(program, uuid.uuid4(), verdict, trial_id, hypothesis_id)


def test_shadow_activation_links_its_own_evidence_without_requalifying_replay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shadow = _verified_shadow()
    activation_id = uuid.uuid4()
    result = StrategyActivationCycleResult(
        "COMPLETE", (), strategy_version=f"paper-{shadow.assessment.evidence_hash[:20]}"
    )
    writes: list[tuple[str, dict[str, object]]] = []

    class _Session:
        def execute(self, statement: object, values: dict[str, object]) -> None:
            writes.append((str(statement), values))

    def activate(*_args: object, **kwargs: object):  # type: ignore[no-untyped-def]
        assert kwargs["evidence_hash"] == shadow.assessment.evidence_hash
        assert kwargs["source_trial_id"] == shadow.source_trial_id
        assert kwargs["reason_code"] == "DETERMINISTIC_PROSPECTIVE_SHADOW_QUALIFIED"
        return result, activation_id

    monkeypatch.setattr(strategy_promotion, "_activate_verified_parameters", activate)
    actual = strategy_promotion._promote_shadow(
        _Session(),  # type: ignore[arg-type]
        active={
            "strategy_id": shadow.program.strategy_id,
            "version": shadow.program.base_strategy_version,
            "parameter_hash": shadow.program.base_parameter_hash,
        },
        shadow=shadow, now=NOW, assessment=None,
    )
    assert actual == result
    assert len(writes) == 1
    sql, values = writes[0]
    assert "INSERT INTO paper_shadow_challenger_promotions" in sql
    assert "UPDATE strategy_trials" not in sql
    assert values["activation_event_id"] == activation_id
    assert values["link_hash"] == shadow_promotion_link_hash(
        program=shadow.program, assessment_id=shadow.assessment_id,
        assessment_evidence_hash=shadow.assessment.evidence_hash,
        activation_event_id=activation_id,
        activated_strategy_version_id=values["version_id"],  # type: ignore[arg-type]
    )


@pytest.mark.parametrize("invalid", ["active_version", "verdict_authority", "program_hash"])
def test_shadow_activation_rejects_changed_identity_before_any_write(invalid: str) -> None:
    shadow = _verified_shadow()
    active = {
        "strategy_id": shadow.program.strategy_id,
        "version": shadow.program.base_strategy_version,
        "parameter_hash": shadow.program.base_parameter_hash,
    }
    if invalid == "active_version":
        active["version"] = "changed"
    elif invalid == "verdict_authority":
        shadow = replace(shadow, assessment=replace(shadow.assessment, live_authority=True))
    else:
        shadow = replace(shadow, assessment=replace(
            shadow.assessment, metrics={**shadow.assessment.metrics, "program_hash": "0" * 64},
        ))
    with pytest.raises(RuntimeError, match="identity is inconsistent"):
        strategy_promotion._promote_shadow(
            None,  # type: ignore[arg-type]
            active=active, shadow=shadow, now=NOW, assessment=None,
        )


def _patch_autopilot_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    """Mocked sessions: a known flat account and no calendar facts: no freeze, no cooldown."""
    monkeypatch.setattr(
        strategy_promotion, "_account_drawdown", lambda *_a, **_k: Decimal("0")
    )
    monkeypatch.setattr(
        strategy_promotion, "_sessions_since_last_promotion", lambda *_a, **_k: None
    )


@pytest.mark.parametrize("safe", [False, True])
def test_governor_routes_independent_shadow_evidence_through_current_safety_gate(
    monkeypatch: pytest.MonkeyPatch, safe: bool,
) -> None:
    factory = MagicMock()
    session = factory.begin.return_value.__enter__.return_value
    source = MagicMock()
    shadow = _verified_shadow()
    source.qualified_for_promotion.return_value = shadow
    active = {"action": "BASELINE", "version": "1.3.0"}
    _patch_autopilot_reads(monkeypatch)
    monkeypatch.setattr(strategy_promotion, "_latest_activation", lambda _: active)
    monkeypatch.setattr(strategy_promotion, "_validate_active_identity", lambda _: None)
    monkeypatch.setattr(
        strategy_promotion, "_next_qualified_challenger", lambda *_args, **_kwargs: None,
    )
    reasons = () if safe else ("PAPER_STRATEGY_SWITCH_DEFERRED_OPEN_POSITIONS",)
    monkeypatch.setattr(
        strategy_promotion, "_switch_safety_reasons", lambda *_args, **_kwargs: reasons,
    )
    promoted = StrategyActivationCycleResult("COMPLETE", (), action="PROMOTED")
    promote = MagicMock(return_value=promoted)
    monkeypatch.setattr(strategy_promotion, "_promote_shadow", promote)

    result = PostgresPaperStrategyGovernor(factory, shadow_repository=source).reconcile(now=NOW)

    source.qualified_for_promotion.assert_called_once_with(session=session, active=active, now=NOW)
    locks = [str(call.args[0]) for call in session.execute.call_args_list]
    assert len(locks) == 2
    assert "paper-strategy-activation" in locks[0]
    assert "portfolio-entry-claim:CHAMPION_PAPER" in locks[1]
    if safe:
        assert result == promoted
        promote.assert_called_once_with(
            session, active=active, shadow=shadow, now=NOW, assessment=None,
        )
    else:
        assert result.status == "DEFERRED"
        assert result.reason_codes == reasons
        promote.assert_not_called()


@pytest.mark.parametrize("shadow_available", [False, True])
def test_replay_below_v2_bar_falls_through_to_shadow_and_reports_reasons(
    monkeypatch: pytest.MonkeyPatch, shadow_available: bool,
) -> None:
    """Autopilot v2: a QUALIFIED replay below the docs/19 section 6 bar never promotes."""
    factory = MagicMock()
    source = MagicMock()
    shadow = _verified_shadow() if shadow_available else None
    source.qualified_for_promotion.return_value = shadow
    active = {"action": "BASELINE", "version": "1.3.0"}
    bar = ("REPLAY_CHALLENGER_TRADES_INSUFFICIENT", "CLEAN_UNIVERSE_GATE_EVIDENCE_MISSING")
    _patch_autopilot_reads(monkeypatch)
    monkeypatch.setattr(strategy_promotion, "_latest_activation", lambda _: active)
    monkeypatch.setattr(strategy_promotion, "_validate_active_identity", lambda _: None)
    monkeypatch.setattr(
        strategy_promotion, "_next_qualified_challenger",
        lambda *_args, **_kwargs: {"trial_hash": "c" * 64, "promotion_bar_reasons": bar},
    )
    monkeypatch.setattr(strategy_promotion, "_switch_safety_reasons", lambda *_a, **_k: ())
    promote = MagicMock(side_effect=AssertionError("replay must not promote"))
    monkeypatch.setattr(strategy_promotion, "_promote", promote)
    promoted = StrategyActivationCycleResult("COMPLETE", (), action="PROMOTED")
    promote_shadow = MagicMock(return_value=promoted)
    monkeypatch.setattr(strategy_promotion, "_promote_shadow", promote_shadow)

    result = PostgresPaperStrategyGovernor(factory, shadow_repository=source).reconcile(now=NOW)

    promote.assert_not_called()
    source.qualified_for_promotion.assert_called_once()
    if shadow_available:
        assert result == promoted
    else:
        assert result.status == "IDLE"
        assert result.reason_codes == bar
        promote_shadow.assert_not_called()


def test_replay_promotion_reasons_read_persisted_all_periods_metrics() -> None:
    periods = {"trades": 260, "average_r": "0.30", "profit_factor": "1.3",
               "winning_trades": 90, "losing_trades": 170}
    gate = {"schema_version": "clean-universe-gate-v1",
            "universes": {"etf": {"passed": True}, "largecap": {"passed": True}}}
    row = {
        "status": "QUALIFIED", "reason_codes": [],
        "metrics": {"governance": {"clean_universe_gate": gate},
                    "challenger": {"all_periods": periods},
                    "base": {"all_periods": {**periods, "average_r": "0.10"}}},
    }
    assert strategy_promotion._replay_promotion_reasons(row) == ()
    without_gate = {**row, "metrics": {**row["metrics"], "governance": {}}}
    assert strategy_promotion._replay_promotion_reasons(without_gate) == (
        "CLEAN_UNIVERSE_GATE_EVIDENCE_MISSING",
    )
    with pytest.raises(RuntimeError, match="incomplete"):
        strategy_promotion._replay_promotion_reasons({**row, "metrics": {"governance": {}}})
    with pytest.raises(RuntimeError, match="malformed"):
        strategy_promotion._replay_promotion_reasons({**row, "metrics": None})


@pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
    reason="requires the local PostgreSQL integration service",
)
def test_governor_cannot_read_switch_evidence_during_portfolio_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = create_engine(
        os.environ["DATABASE_URL"],
        connect_args={"options": "-c lock_timeout=250ms"},
    )
    reads: list[bool] = []

    def no_active(_session: Session) -> None:
        reads.append(True)

    monkeypatch.setattr(strategy_promotion, "_latest_activation", no_active)
    governor = PostgresPaperStrategyGovernor(sessionmaker(bind=engine))
    try:
        with engine.begin() as claiming_connection:
            claiming_connection.execute(
                text(
                    "SELECT pg_advisory_xact_lock("
                    "hashtextextended('portfolio-entry-claim:CHAMPION_PAPER', 0))"
                )
            )
            with pytest.raises(DBAPIError) as failure:
                governor.reconcile(now=NOW)
            assert getattr(failure.value.orig, "sqlstate", None) == "55P03"
            assert reads == []

        assert governor.reconcile(now=NOW).reason_codes == ("NO_PAPER_STRATEGY_AUTHORITY",)
        assert reads == [True]
    finally:
        engine.dispose()


@pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
    reason="requires the migrated local PostgreSQL integration service",
)
def test_waiting_governor_reads_newly_committed_breaker_before_promotion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Override only the breaker relation in a disposable schema; the production
    # safety query still runs, without leaving events in the append-only ledger.
    schema = f"activation_race_{uuid.uuid4().hex}"
    admin = create_engine(os.environ["DATABASE_URL"])
    engine = create_engine(
        os.environ["DATABASE_URL"],
        connect_args={"options": f"-c search_path={schema},public -c lock_timeout=3000ms"},
    )
    waiting = Event()
    monkeypatch.setattr(
        strategy_promotion, "_latest_activation",
        lambda _: {"action": "BASELINE", "version": "test-current"},
    )
    monkeypatch.setattr(strategy_promotion, "_validate_active_identity", lambda _: None)
    monkeypatch.setattr(
        strategy_promotion, "_account_drawdown", lambda *_a, **_k: Decimal("0")
    )
    monkeypatch.setattr(
        strategy_promotion, "_next_qualified_challenger",
        lambda *_args, **_kwargs: {"trial_hash": "a" * 64},
    )

    def forbidden_promotion(*_args: object, **_kwargs: object) -> None:
        pytest.fail("A breaker committed during the lock wait must prevent promotion.")

    monkeypatch.setattr(strategy_promotion, "_promote", forbidden_promotion)

    @event.listens_for(engine, "before_cursor_execute")
    def signal_portfolio_wait(  # type: ignore[no-untyped-def]
        _connection, _cursor, statement, _parameters, _context, _executemany
    ):
        if "pg_advisory_xact_lock" in statement and "portfolio-entry-claim" in statement:
            waiting.set()

    try:
        with admin.begin() as setup:
            setup.execute(text(f'CREATE SCHEMA "{schema}"'))
            setup.execute(text(
                f'CREATE TABLE "{schema}".circuit_breaker_events '
                '(LIKE public.circuit_breaker_events INCLUDING ALL)'
            ))
        governor = PostgresPaperStrategyGovernor(sessionmaker(bind=engine))
        with ThreadPoolExecutor(max_workers=1) as pool:
            with admin.begin() as writer:
                writer.execute(text(
                    "SELECT pg_advisory_xact_lock("
                    "hashtextextended('portfolio-entry-claim:CHAMPION_PAPER', 0))"
                ))
                future = pool.submit(governor.reconcile, now=NOW)
                assert waiting.wait(timeout=2), "governor did not reach the portfolio lock"
                writer.execute(text(
                    f'INSERT INTO "{schema}".circuit_breaker_events '
                    '(id, scope_type, scope_key, breaker_type, event_version, state, '
                    'reason_code, event_hash, evidence, idempotency_key, occurred_at) '
                    "VALUES (:id, 'PORTFOLIO', 'CHAMPION_PAPER', 'TEST_RACE', 1, 'OPEN', "
                    "'TEST_RACE', :hash, '{}'::jsonb, 'test-race', :now)"
                ), {"id": uuid.uuid4(), "hash": "b" * 64, "now": NOW})
            result = future.result(timeout=5)
        assert result.status == "DEFERRED"
        assert "PAPER_STRATEGY_SWITCH_DEFERRED_CIRCUIT_BREAKER" in result.reason_codes
    finally:
        engine.dispose()
        with admin.begin() as cleanup:
            cleanup.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        admin.dispose()


class _Governor:
    def __init__(
        self,
        result: StrategyActivationCycleResult | None = None,
        failure: Exception | None = None,
    ) -> None:
        self.result = result or StrategyActivationCycleResult("IDLE", ("NO_QUALIFIED_CHALLENGER",))
        self.failure = failure
        self.called = False

    def reconcile(self, *, now: datetime) -> StrategyActivationCycleResult:
        assert now == NOW
        self.called = True
        if self.failure is not None:
            raise self.failure
        return self.result


class _TrialRepository:
    def next_input(self, *, evaluator_version: str):  # type: ignore[no-untyped-def]
        assert evaluator_version
        return None

    def persist(self, **kwargs):  # type: ignore[no-untyped-def]
        raise AssertionError("No trial should be persisted without a source.")


def _settings(*, activation: bool = True) -> Settings:
    return Settings.from_env(
        {
            "STRATEGY_TRIAL_ENABLED": "true",
            "STRATEGY_ACTIVATION_ENABLED": "true" if activation else "false",
        }
    )


def test_activation_cycle_is_explicitly_gated_and_sanitizes_failures() -> None:
    disabled = _Governor()
    result = run_strategy_activation_cycle(
        settings=_settings(activation=False), governor=disabled, now=NOW
    )
    assert result.reason_codes == ("PAPER_STRATEGY_ACTIVATION_DISABLED",)
    assert not disabled.called

    deferred_governor = _Governor(
        StrategyActivationCycleResult(
            "DEFERRED",
            (
                "PAPER_STRATEGY_SWITCH_REQUIRES_FRESH_CLEAR_CHECKPOINT",
                "PAPER_STRATEGY_SWITCH_DEFERRED_OPEN_POSITIONS",
                "PAPER_STRATEGY_SWITCH_DEFERRED_NONTERMINAL_ENTRY",
            ),
        )
    )
    deferred = run_strategy_activation_cycle(
        settings=_settings(), governor=deferred_governor, now=NOW
    )
    assert deferred.status == "DEFERRED"
    assert deferred_governor.called
    assert deferred.reason_codes == deferred_governor.result.reason_codes

    failed = run_strategy_activation_cycle(
        settings=_settings(),
        governor=_Governor(failure=RuntimeError("secret-value")),
        now=NOW,
    )
    assert failed.status == "FAILED_CLOSED"
    assert failed.reason_codes == ("PAPER_STRATEGY_GOVERNOR_RUNTIMEERROR",)
    assert "secret" not in str(failed)


@pytest.mark.parametrize(
    "legacy_evaluator",
    ("trend-pullback-daily-replay-v1", "trend-pullback-daily-replay-v2"),
)
def test_legacy_trial_verdicts_can_never_promote(legacy_evaluator: str) -> None:
    assert EVALUATOR_VERSION.endswith("v5")
    with pytest.raises(RuntimeError, match="evaluator identity is unsupported"):
        _promote(
            None,  # type: ignore[arg-type]
            active={},
            challenger={"evaluator_version": legacy_evaluator},
            now=NOW,
            assessment=None,
        )


def test_switch_rejects_stale_checkpoint_open_position_and_pending_entry(monkeypatch) -> None:
    monkeypatch.setattr("swing_trading_assistant.strategy.switch_safety.unresolved_entries",
                        lambda *args, **kwargs: True)
    class _Result:
        def __init__(self, value: object) -> None:
            self.value = value

        def mappings(self) -> _Result:
            return self

        def one_or_none(self) -> object:
            return self.value

        def scalar_one(self) -> object:
            return self.value

    class _Session:
        def __init__(self) -> None:
            self.results = iter(
                (
                    {
                        "status": "CLEAR",
                        "broker": "ALPACA_PAPER",
                        "broker_observed_at": NOW - timedelta(minutes=11),
                        "is_complete": True,
                        # Open exposure is broker snapshot evidence, not `positions`.
                        "snapshot_has_positions": True,
                        "actual_positions": {}, "expected_positions": {},
                    },
                    0,
                )
            )

        def execute(self, *_: object, **__: object) -> _Result:
            return _Result(next(self.results))

    reasons = _switch_safety_reasons(_Session(), now=NOW)  # type: ignore[arg-type]

    assert reasons == (
        "PAPER_STRATEGY_SWITCH_REQUIRES_FRESH_CLEAR_CHECKPOINT",
        "PAPER_STRATEGY_SWITCH_DEFERRED_UNPROTECTED_POSITIONS",
        "PAPER_STRATEGY_SWITCH_DEFERRED_NONTERMINAL_ENTRY",
    )


def test_promotion_mode_evidence_validation_is_fail_closed() -> None:
    calibration = {
        "scope": "CURRENT_CHAMPION_PAPER_AND_ACCEPTED_SHADOW",
        "complete": True,
        "qualifies_challenger": False,
        "paper_closed_trades": 2,
        "shadow_observations": 3,
        "matched_horizon_sessions": 10,
        "paper_average_gross_return": "-0.01",
        "shadow_average_close_return": "0.01",
        "return_delta": "-0.02",
        "evidence_hash": "a" * 64,
    }

    assert _current_champion_calibration_is_valid(calibration)
    assert _optional_challenger_comparison_is_valid(None)
    assert not _current_champion_calibration_is_valid({**calibration, "qualifies_challenger": True})
    assert not _optional_challenger_comparison_is_valid(calibration)
    assert _promotion_evidence_mode_is_valid("ELAPSED_EVIDENCE")
    assert _promotion_evidence_mode_is_valid("SIGNAL_STARVATION_REPLAY")
    assert not _promotion_evidence_mode_is_valid("EARLY_DIAGNOSTIC_REPLAY")


def test_promotion_rejects_trial_ordinal_outside_frozen_generation_limit() -> None:
    assert _valid_trial_ordinal_for_promotion(8, 8)
    assert not _valid_trial_ordinal_for_promotion(9, 9)
    assert not _valid_trial_ordinal_for_promotion(8, 9)


def test_governor_cycle_runs_trial_before_activation_and_surfaces_promotion() -> None:
    promotion = StrategyActivationCycleResult(
        "COMPLETE",
        ("DETERMINISTIC_CHALLENGER_TRIAL_QUALIFIED",),
        action="PROMOTED",
        strategy_version="paper-abc",
        trial_hash="a" * 64,
    )
    result = run_governor_cycle(
        settings=_settings(),
        trial_repository=_TrialRepository(),
        strategy_governor=_Governor(promotion),
        now=NOW,
    )
    assert result.status == "COMPLETE"
    assert result.trial == TrialCycleResult("IDLE", ("NO_PENDING_STRATEGY_HYPOTHESIS",))
    assert result.activation.action == "PROMOTED"


def test_ps_071_short_shadow_calendar_keeps_governor_cycling_and_healthy() -> None:
    from scripts.cloud_healthcheck import _runtime_report_healthy

    class _SkippedShadow:
        def run(self, *, now: datetime) -> ShadowGovernanceCycleResult:
            del now
            return ShadowGovernanceCycleResult(
                status="IDLE", nomination_skipped_reason="CALENDAR_COVERAGE_INSUFFICIENT"
            )

    reports: list[str] = []
    run_governor_loop(
        settings=_settings(),
        trial_repository=_TrialRepository(),
        strategy_governor=_Governor(),
        shadow_governance=_SkippedShadow(),
        clock=lambda: NOW,
        sleep=lambda _: None,
        emit=reports.append,
        max_cycles=2,
    )
    assert len(reports) == 2
    for raw in reports:
        report = json.loads(raw)
        assert report["shadow"]["nomination_skipped_reason"] == "CALENDAR_COVERAGE_INSUFFICIENT"
        assert report["status"] == "IDLE"
        assert _runtime_report_healthy("governor", report)


@pytest.fixture
def governor_log(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch,
) -> pytest.LogCaptureFixture:
    # Migration tests run alembic's fileConfig, which disables existing loggers.
    import swing_trading_assistant.governor as governor_module

    monkeypatch.setattr(governor_module._LOGGER, "disabled", False)
    return caplog


def test_ps_074_shadow_exception_fails_closed_without_stopping_trial_or_activation(
    governor_log: pytest.LogCaptureFixture,
) -> None:
    """Production 2026-10-01 23:13Z: an exception inside Shadow governance aborted the
    governor cycle before trials and activation and crash-looped the role (88+
    restarts). Shadow must fail closed on its own; the governor keeps cycling."""
    from scripts.cloud_healthcheck import _governor_shadow_failed, _runtime_report_healthy

    class _RaisingShadow:
        calls = 0

        def run(self, *, now: datetime) -> ShadowGovernanceCycleResult:
            _RaisingShadow.calls += 1
            raise ValueError("Shadow detail that must not reach the report")

    governor = _Governor(StrategyActivationCycleResult("IDLE", ("NO_QUALIFIED_CHALLENGER",)))
    reports: list[str] = []
    run_governor_loop(
        settings=_settings(),
        trial_repository=_TrialRepository(),
        strategy_governor=governor,
        shadow_governance=_RaisingShadow(),
        clock=lambda: NOW,
        sleep=lambda _: None,
        emit=reports.append,
        max_cycles=2,
    )
    assert _RaisingShadow.calls == 2 and len(reports) == 2
    assert governor.called
    for raw in reports:
        assert "must not reach" not in raw
        report = json.loads(raw)
        assert report["shadow"] == {
            "status": "FAILED_CLOSED", "nominated": False, "expired_plans": 0,
            "assessed": False, "nomination_skipped_reason": None,
            "failure_reason": "SHADOW_GOVERNANCE_EXCEPTION", "generation_reads": 0,
            "generation_admitted": False,
        }
        assert report["trial"]["status"] == "IDLE"
        assert report["activation"]["status"] == "IDLE"
        assert report["status"] == "FAILED_CLOSED"
        # Degraded Shadow warning, not a failed governor cycle.
        assert _governor_shadow_failed(report)
        assert _runtime_report_healthy("governor", report)
    assert (
        "SHADOW_GOVERNANCE_FAILED_CLOSED reason=SHADOW_GOVERNANCE_EXCEPTION" in governor_log.text
    )
    # A failed trial or activation still makes the cycle unhealthy.
    report = json.loads(reports[0])
    report["activation"]["status"] = "FAILED_CLOSED"
    assert not _runtime_report_healthy("governor", report)


def test_ps_074_nomination_skip_reason_is_logged(
    governor_log: pytest.LogCaptureFixture,
) -> None:
    class _SkippedShadow:
        def run(self, *, now: datetime) -> ShadowGovernanceCycleResult:
            return ShadowGovernanceCycleResult(
                status="IDLE", nomination_skipped_reason="CALENDAR_COVERAGE_INSUFFICIENT",
            )

    result = run_governor_cycle(
        settings=_settings(), trial_repository=_TrialRepository(),
        strategy_governor=_Governor(), shadow_governance=_SkippedShadow(), now=NOW,
    )
    assert result.status == "IDLE" and result.shadow.failure_reason is None
    assert "SHADOW_NOMINATION_SKIPPED reason=CALENDAR_COVERAGE_INSUFFICIENT" in governor_log.text


def test_governor_cycle_fails_closed_when_activation_fails() -> None:
    result = run_governor_cycle(
        settings=_settings(),
        trial_repository=_TrialRepository(),
        strategy_governor=_Governor(failure=RuntimeError("boom")),
        now=NOW,
    )
    assert result.status == "FAILED_CLOSED"


def test_insufficient_promoted_sample_does_not_deadlock_qualified_challenger(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Transaction:
        def __enter__(self) -> object:
            return self

        def __exit__(self, *_: object) -> None:
            return None

        def execute(self, *_: object, **__: object) -> None:
            return None

    class _Factory:
        def begin(self) -> _Transaction:
            return _Transaction()

    active = {
        "action": "PROMOTED",
        "version": "paper-current",
        "strategy_version_id": "active-id",
        "prior_strategy_version_id": "prior-id",
        "trial_id": "active-trial",
        "trial_hash": "a" * 64,
    }
    _patch_autopilot_reads(monkeypatch)
    monkeypatch.setattr(
        strategy_promotion, "_apply_autopilot_rollback",
        lambda _session, *, active, assessment, now: assessment,
    )
    assessment = RuntimeAssessment(
        status="INSUFFICIENT",
        reason_codes=("PROMOTED_RUNTIME_SAMPLE_INSUFFICIENT",),
        evidence_cutoff=NOW,
        evidence_hash="b" * 64,
        metrics={},
    )
    challenger = {"trial_hash": "c" * 64}
    promoted = StrategyActivationCycleResult(
        "COMPLETE",
        ("DETERMINISTIC_CHALLENGER_TRIAL_QUALIFIED",),
        action="PROMOTED",
        strategy_version="paper-next",
        trial_hash="c" * 64,
        assessment_status="INSUFFICIENT",
    )
    monkeypatch.setattr(strategy_promotion, "_latest_activation", lambda _: active)
    monkeypatch.setattr(strategy_promotion, "_validate_active_identity", lambda _: None)
    monkeypatch.setattr(
        strategy_promotion,
        "_assess_promoted_release",
        lambda *_args, **_kwargs: assessment,
    )
    monkeypatch.setattr(
        strategy_promotion,
        "_persist_assessment",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        strategy_promotion,
        "_next_qualified_challenger",
        lambda *_args, **_kwargs: challenger,
    )
    monkeypatch.setattr(
        strategy_promotion,
        "_switch_safety_reasons",
        lambda *_args, **_kwargs: (),
    )
    monkeypatch.setattr(
        strategy_promotion,
        "_promote",
        lambda *_args, **_kwargs: promoted,
    )

    result = PostgresPaperStrategyGovernor(_Factory()).reconcile(now=NOW)  # type: ignore[arg-type]

    assert result == promoted


def test_runtime_rollback_waits_for_sample_except_hard_safety_guards() -> None:
    single_loss = _classify_runtime_evidence(
        closed_trades=1,
        average_r=Decimal("-1"),
        maximum_drawdown=Decimal("1"),
        maximum_losing_streak=1,
        incomplete_codes=[],
    )
    assert single_loss == (
        "INSUFFICIENT",
        ("PROMOTED_RUNTIME_SAMPLE_INSUFFICIENT",),
    )

    losing_streak = _classify_runtime_evidence(
        closed_trades=5,
        average_r=Decimal("-1"),
        maximum_drawdown=Decimal("5"),
        maximum_losing_streak=5,
        incomplete_codes=[],
    )
    assert losing_streak == (
        "DEGRADED",
        ("PROMOTED_CONSECUTIVE_LOSS_LIMIT_BREACHED",),
    )

    sampled_degradation = _classify_runtime_evidence(
        closed_trades=8,
        average_r=Decimal("-0.30"),
        maximum_drawdown=Decimal("4"),
        maximum_losing_streak=3,
        incomplete_codes=[],
    )
    assert sampled_degradation == (
        "DEGRADED",
        ("PROMOTED_AVERAGE_R_DEGRADED", "PROMOTED_DRAWDOWN_LIMIT_BREACHED"),
    )


class _LockOnlyFactory:
    class _Transaction:
        def __enter__(self) -> object:
            return self

        def __exit__(self, *_: object) -> None:
            return None

        def execute(self, *_: object, **__: object) -> None:
            return None

    def begin(self) -> _LockOnlyFactory._Transaction:
        return self._Transaction()


def _frozen_active(reason: str = "PROMOTED_CONSECUTIVE_LOSS_LIMIT_BREACHED") -> dict[str, Any]:
    return {
        "action": "FROZEN", "version": "paper-current", "reason_codes": [reason],
        "trial_hash": "a" * 64, "prior_strategy_version_id": "prior-id",
        "strategy_version_id": "frozen-id", "activation_event_id": "event-id",
        "trial_id": None,
    }


@pytest.mark.parametrize("drawdown", [Decimal("0"), Decimal("0.10"), None])
def test_w27_frozen_release_is_held_for_owner_reactivation_never_rolled_back(
    monkeypatch: pytest.MonkeyPatch, drawdown: Decimal | None,
) -> None:
    """Production 2026-11-20: a safe switch must not append ROLLED_BACK."""
    active = _frozen_active()
    _patch_autopilot_reads(monkeypatch)
    monkeypatch.setattr(strategy_promotion, "_account_drawdown", lambda *_a, **_k: drawdown)
    monkeypatch.setattr(strategy_promotion, "_latest_activation", lambda _: active)
    monkeypatch.setattr(strategy_promotion, "_validate_active_identity", lambda _: None)
    monkeypatch.setattr(strategy_promotion, "_switch_safety_reasons", lambda *_a, **_k: ())
    append = MagicMock()
    retire = MagicMock()
    monkeypatch.setattr(strategy_promotion, "_append_activation", append)
    monkeypatch.setattr(strategy_promotion, "_retire_unsubmitted_plans", retire)

    result = PostgresPaperStrategyGovernor(_LockOnlyFactory()).reconcile(now=NOW)  # type: ignore[arg-type]

    assert result == StrategyActivationCycleResult(
        "DEFERRED", (strategy_promotion.FROZEN_AWAITING_OWNER_REACTIVATION,),
        action="FROZEN", strategy_version="paper-current", trial_hash="a" * 64,
    )
    append.assert_not_called()
    retire.assert_not_called()
    assert not hasattr(strategy_promotion, "_rollback_if_safe")


def test_w27_hard_frozen_release_is_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    active = _frozen_active(paper_autopilot.HARD_FREEZE_REASON)
    monkeypatch.setattr(strategy_promotion, "_latest_activation", lambda _: active)
    monkeypatch.setattr(strategy_promotion, "_validate_active_identity", lambda _: None)
    drawdown = MagicMock()
    monkeypatch.setattr(strategy_promotion, "_account_drawdown", drawdown)

    result = PostgresPaperStrategyGovernor(_LockOnlyFactory()).reconcile(now=NOW)  # type: ignore[arg-type]

    assert (result.status, result.action, result.reason_codes) == (
        "DEFERRED", "FROZEN", (paper_autopilot.HARD_FREEZE_REASON,))
    drawdown.assert_not_called()


def test_w27_frozen_release_still_hard_freezes_past_the_account_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    active = _frozen_active()
    monkeypatch.setattr(strategy_promotion, "_latest_activation", lambda _: active)
    monkeypatch.setattr(strategy_promotion, "_validate_active_identity", lambda _: None)
    monkeypatch.setattr(
        strategy_promotion, "_account_drawdown", lambda *_a, **_k: Decimal("0.16"))
    frozen = StrategyActivationCycleResult(
        "COMPLETE", (paper_autopilot.HARD_FREEZE_REASON,), action="FROZEN")
    freeze = MagicMock(return_value=frozen)
    monkeypatch.setattr(strategy_promotion, "_freeze", freeze)

    result = PostgresPaperStrategyGovernor(_LockOnlyFactory()).reconcile(now=NOW)  # type: ignore[arg-type]

    assert result == frozen
    assert freeze.call_args.kwargs["reason_codes"] == (paper_autopilot.HARD_FREEZE_REASON,)
    assert freeze.call_args.kwargs["identity_suffix"] == "hard-freeze:event-id"


def test_w27_owner_research_activation_does_not_unfreeze(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The only owner activation entry point refuses a FROZEN release today."""
    factory = MagicMock()
    active = {**_frozen_active(), "version": BASELINE_RELEASE.version,
              "parameter_hash": BASELINE_RELEASE.parameter_hash}
    monkeypatch.setattr(strategy_promotion, "_latest_activation", lambda _: active)
    monkeypatch.setattr(strategy_promotion, "_validate_active_identity", lambda _: None)
    activate = MagicMock()
    monkeypatch.setattr(strategy_promotion, "_activate_parameters", activate)

    with pytest.raises(RuntimeError, match="authority changed"):
        PostgresPaperStrategyGovernor(factory).activate_owner_research(
            now=NOW, approval_reference="owner-test",
            expected_base_version=BASELINE_RELEASE.version,
            expected_base_parameter_hash=BASELINE_RELEASE.parameter_hash, execute=True,
        )
    activate.assert_not_called()


def test_unknown_drawdown_blocks_promotion_of_qualified_challenger(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    active = {"action": "BASELINE", "version": "1.3.0"}
    _patch_autopilot_reads(monkeypatch)
    monkeypatch.setattr(strategy_promotion, "_account_drawdown", lambda *_a, **_k: None)
    monkeypatch.setattr(strategy_promotion, "_latest_activation", lambda _: active)
    monkeypatch.setattr(strategy_promotion, "_validate_active_identity", lambda _: None)
    monkeypatch.setattr(
        strategy_promotion, "_next_qualified_challenger",
        lambda *_a, **_k: {"trial_hash": "c" * 64},
    )
    monkeypatch.setattr(strategy_promotion, "_switch_safety_reasons", lambda *_a, **_k: ())
    promote = MagicMock()
    monkeypatch.setattr(strategy_promotion, "_promote", promote)

    result = PostgresPaperStrategyGovernor(_LockOnlyFactory()).reconcile(now=NOW)  # type: ignore[arg-type]

    assert result.status == "DEFERRED"
    assert result.reason_codes == (paper_autopilot.ACCOUNT_DRAWDOWN_UNKNOWN_REASON,)
    promote.assert_not_called()


def test_unknown_drawdown_without_challenger_stays_idle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    active = {"action": "BASELINE", "version": "1.3.0"}
    _patch_autopilot_reads(monkeypatch)
    monkeypatch.setattr(strategy_promotion, "_account_drawdown", lambda *_a, **_k: None)
    monkeypatch.setattr(strategy_promotion, "_latest_activation", lambda _: active)
    monkeypatch.setattr(strategy_promotion, "_validate_active_identity", lambda _: None)
    monkeypatch.setattr(
        strategy_promotion, "_next_qualified_challenger", lambda *_a, **_k: None,
    )

    result = PostgresPaperStrategyGovernor(_LockOnlyFactory()).reconcile(now=NOW)  # type: ignore[arg-type]

    assert result.status == "IDLE"
    assert result.reason_codes == ("NO_QUALIFIED_CHALLENGER",)
