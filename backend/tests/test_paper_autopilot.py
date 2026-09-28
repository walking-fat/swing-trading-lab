"""Deterministic Paper auto-promotion envelope (docs/18 T5)."""

from decimal import Decimal

import pytest

from swing_trading_assistant.strategy import paper_autopilot as autopilot
from swing_trading_assistant.strategy.paper_autopilot import ShadowComparison


@pytest.mark.parametrize(
    ("status", "codes", "expected"),
    [
        ("QUALIFIED", (), True),
        ("INCOMPLETE", ("BOUNDED_RESEARCH_REPLAY_NON_PROMOTABLE",), True),
        ("INCOMPLETE", ("BOUNDED_RESEARCH_REPLAY_NON_PROMOTABLE",
                        "INSUFFICIENT_HOLDOUT_TRADES"), False),
        ("INCOMPLETE", ("EARLY_DIAGNOSTIC_REPLAY_NON_PROMOTABLE",), False),
        ("INCOMPLETE", ("EXECUTION_DIAGNOSTIC_REPLAY_NON_PROMOTABLE",), False),
        ("REJECTED", ("HOLDOUT_PROFIT_FACTOR_BELOW_MINIMUM",), False),
        ("QUALIFIED", ("ANYTHING",), False),
    ],
)
def test_replay_qualified(status: str, codes: tuple[str, ...], expected: bool) -> None:
    assert autopilot.replay_qualified(status, codes) is expected


def _shadow(**overrides: object) -> ShadowComparison:
    values: dict[str, object] = {
        "challenger_trades": 12,
        "challenger_average_r": Decimal("0.30"),
        "base_average_r": Decimal("0.30"),
        "challenger_drawdown": Decimal("0.05"),
        "base_drawdown": Decimal("0.03"),
    }
    values.update(overrides)
    return ShadowComparison(**values)  # type: ignore[arg-type]


def test_shadow_envelope_boundaries() -> None:
    assert autopilot.shadow_rejection_reasons(_shadow()) == ()
    assert autopilot.shadow_rejection_reasons(_shadow(challenger_trades=11)) == (
        "SHADOW_CHALLENGER_TRADES_INSUFFICIENT",
    )
    assert autopilot.shadow_rejection_reasons(
        _shadow(challenger_average_r=Decimal("0.29"))
    ) == ("SHADOW_CHALLENGER_AVERAGE_R_BELOW_BASE",)
    assert autopilot.shadow_rejection_reasons(
        _shadow(challenger_drawdown=Decimal("0.0501"))
    ) == ("SHADOW_CHALLENGER_DRAWDOWN_DEGRADED",)
    assert autopilot.shadow_rejection_reasons(
        _shadow(base_average_r=None, challenger_average_r=Decimal("0"))
    ) == ("SHADOW_CHALLENGER_AVERAGE_R_NOT_POSITIVE",)
    assert autopilot.shadow_rejection_reasons(_shadow(challenger_average_r=None)) == (
        "SHADOW_CHALLENGER_AVERAGE_R_UNAVAILABLE",
    )


def test_one_promotion_per_ten_sessions() -> None:
    assert autopilot.promotion_cooldown_reasons(None) == ()
    assert autopilot.promotion_cooldown_reasons(9) == ("PAPER_PROMOTION_COOLDOWN_ACTIVE",)
    assert autopilot.promotion_cooldown_reasons(10) == ()


def test_rollback_rules() -> None:
    def reasons(**kwargs: object) -> tuple[str, ...]:
        values: dict[str, object] = {
            "closed_trades": 20,
            "average_r": Decimal("0.09"),
            "base_average_r": Decimal("0.30"),
            "equity_drawdown_since_promotion": Decimal("0.02"),
        }
        values.update(kwargs)
        return autopilot.rollback_reasons(**values)  # type: ignore[arg-type]

    assert reasons() == ("PROMOTED_AVERAGE_R_BELOW_BASE",)
    assert reasons(average_r=Decimal("0.10")) == ()  # exactly base - 0.2R
    assert reasons(closed_trades=19) == ()
    assert reasons(base_average_r=None) == ()
    assert reasons(average_r=Decimal("0.5"), equity_drawdown_since_promotion=Decimal("0.0801")) == (
        "PROMOTED_EQUITY_DRAWDOWN_LIMIT_BREACHED",
    )
    assert reasons(average_r=Decimal("0.5"), equity_drawdown_since_promotion=Decimal("0.08")) == ()


def test_hard_freeze_and_drawdown_math() -> None:
    assert autopilot.maximum_drawdown_fraction(
        [Decimal("100"), Decimal("120"), Decimal("90"), Decimal("130")]
    ) == Decimal("0.25")
    assert not autopilot.hard_freeze_required(None)
    assert not autopilot.hard_freeze_required(Decimal("0.15"))
    assert autopilot.hard_freeze_required(Decimal("0.1501"))
    with pytest.raises(ValueError):
        autopilot.maximum_drawdown_fraction([Decimal("0")])
