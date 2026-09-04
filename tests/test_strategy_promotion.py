from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

from swing_trading_assistant.config import Settings
from swing_trading_assistant.governor import run_governor_cycle
from swing_trading_assistant.strategy.promotion import (
    StrategyActivationCycleResult,
    _classify_runtime_evidence,
    run_strategy_activation_cycle,
)
from swing_trading_assistant.strategy.trials import TrialCycleResult

NOW = datetime(2026, 9, 4, 16, tzinfo=UTC)


class _Governor:
    def __init__(
        self,
        result: StrategyActivationCycleResult | None = None,
        failure: Exception | None = None,
    ) -> None:
        self.result = result or StrategyActivationCycleResult(
            "IDLE", ("NO_QUALIFIED_CHALLENGER",)
        )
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

    failed = run_strategy_activation_cycle(
        settings=_settings(),
        governor=_Governor(failure=RuntimeError("secret-value")),
        now=NOW,
    )
    assert failed.status == "FAILED_CLOSED"
    assert failed.reason_codes == ("PAPER_STRATEGY_GOVERNOR_RUNTIMEERROR",)
    assert "secret" not in str(failed)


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
    assert result.trial == TrialCycleResult(
        "IDLE", ("NO_PENDING_STRATEGY_HYPOTHESIS",)
    )
    assert result.activation.action == "PROMOTED"


def test_governor_cycle_fails_closed_when_activation_fails() -> None:
    result = run_governor_cycle(
        settings=_settings(),
        trial_repository=_TrialRepository(),
        strategy_governor=_Governor(failure=RuntimeError("boom")),
        now=NOW,
    )
    assert result.status == "FAILED_CLOSED"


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
