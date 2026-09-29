"""Deterministic Paper auto-promotion envelope v2 (docs/18 T5 envelope, docs/19 section 6 bar)."""

from decimal import Decimal

import pytest

from swing_trading_assistant.strategy import paper_autopilot as autopilot
from swing_trading_assistant.strategy.paper_autopilot import EvidenceBar, ShadowComparison


def test_policy_version_and_bar_constants_match_docs_19_section_6() -> None:
    assert autopilot.AUTOPILOT_POLICY_VERSION == "paper-auto-promotion-v2"
    assert autopilot.PROMOTION_MINIMUM_TRADES == 250
    assert autopilot.SHADOW_MINIMUM_TRADES == 250
    assert str(autopilot.PROMOTION_MINIMUM_AVERAGE_R) == "0.15"
    assert str(autopilot.PROMOTION_MINIMUM_AVERAGE_R_IMPROVEMENT) == "0.10"
    assert str(autopilot.PROMOTION_MINIMUM_PROFIT_FACTOR) == "1.0"
    assert autopilot.CLEAN_UNIVERSES == ("etf", "largecap")
    assert autopilot.CORE_SYMBOL == "QQQ"
    # Safety valves are unchanged by v2.
    assert autopilot.ROLLBACK_MINIMUM_TRADES == 20
    assert str(autopilot.ROLLBACK_AVERAGE_R_MARGIN) == "0.20"
    assert str(autopilot.ROLLBACK_EQUITY_DRAWDOWN) == "0.08"
    assert str(autopilot.HARD_FREEZE_ACCOUNT_DRAWDOWN) == "0.15"


@pytest.mark.parametrize(
    ("status", "codes", "expected"),
    [
        ("QUALIFIED", (), True),
        # v1 promoted on bounded research replay alone; v2 does not.
        ("INCOMPLETE", ("BOUNDED_RESEARCH_REPLAY_NON_PROMOTABLE",), False),
        ("INCOMPLETE", ("BOUNDED_RESEARCH_REPLAY_NON_PROMOTABLE",
                        "INSUFFICIENT_HOLDOUT_TRADES"), False),
        ("INCOMPLETE", ("EARLY_DIAGNOSTIC_REPLAY_NON_PROMOTABLE",), False),
        ("REJECTED", ("HOLDOUT_PROFIT_FACTOR_BELOW_MINIMUM",), False),
        ("QUALIFIED", ("ANYTHING",), False),
    ],
)
def test_replay_qualified(status: str, codes: tuple[str, ...], expected: bool) -> None:
    assert autopilot.replay_qualified(status, codes) is expected


def _bar(**overrides: object) -> EvidenceBar:
    values: dict[str, object] = {
        "trades": 250,
        "average_r": Decimal("0.15"),
        "base_average_r": Decimal("0.05"),
        "profit_factor": Decimal("1.0"),
        "profit_factor_unbounded": False,
    }
    values.update(overrides)
    return EvidenceBar(**values)  # type: ignore[arg-type]


def test_evidence_bar_boundaries() -> None:
    reasons = lambda **kw: autopilot.evidence_bar_reasons(_bar(**kw), prefix="X")  # noqa: E731
    assert reasons() == ()
    assert reasons(trades=249) == ("X_TRADES_INSUFFICIENT",)
    assert reasons(average_r=Decimal("0.149"), base_average_r=Decimal("0")) == (
        "X_AVERAGE_R_BELOW_MINIMUM",
    )
    assert reasons(average_r=Decimal("0.149")) == (  # below both bars at once
        "X_AVERAGE_R_BELOW_MINIMUM", "X_AVERAGE_R_IMPROVEMENT_INSUFFICIENT",
    )
    assert reasons(average_r=Decimal("0.2"), base_average_r=Decimal("0.101")) == (
        "X_AVERAGE_R_IMPROVEMENT_INSUFFICIENT",
    )
    assert reasons(average_r=Decimal("0.2"), base_average_r=Decimal("0.10")) == ()
    assert reasons(base_average_r=None) == ()  # No incumbent trades: absolute bar only.
    assert reasons(profit_factor=Decimal("0.999")) == ("X_PROFIT_FACTOR_BELOW_MINIMUM",)
    assert reasons(profit_factor=None) == ("X_PROFIT_FACTOR_UNAVAILABLE",)
    assert reasons(profit_factor=None, profit_factor_unbounded=True) == ()
    assert reasons(average_r=None) == ("X_AVERAGE_R_UNAVAILABLE",)
    assert reasons(trades=0, average_r=None, profit_factor=None, profit_factor_unbounded=True) == (
        "X_TRADES_INSUFFICIENT", "X_AVERAGE_R_UNAVAILABLE", "X_PROFIT_FACTOR_UNAVAILABLE",
    )


def test_core_only_standing_challenger() -> None:
    reasons = autopilot.core_only_reasons
    assert reasons(Decimal("0.10"), Decimal("0.10"), prefix="X") == ()
    assert reasons(Decimal("0.0999"), Decimal("0.10"), prefix="X") == ("X_BELOW_CORE_ONLY",)
    assert reasons(None, Decimal("0.10"), prefix="X") == ("X_CORE_ONLY_BENCHMARK_UNAVAILABLE",)
    assert reasons(Decimal("0.5"), None, prefix="X") == ("X_CORE_ONLY_BENCHMARK_UNAVAILABLE",)
    assert autopilot.core_only_return(Decimal("400"), Decimal("440")) == Decimal("0.1")
    with pytest.raises(ValueError):
        autopilot.core_only_return(Decimal("0"), Decimal("440"))


def _gate(etf: object = True, largecap: object = True) -> dict[str, object]:
    return {
        "schema_version": "clean-universe-gate-v1",
        "universes": {"etf": {"passed": etf}, "largecap": {"passed": largecap}},
    }


def test_clean_universe_gate_requires_both_clean_universes() -> None:
    reasons = autopilot.clean_universe_gate_reasons
    assert reasons(_gate()) == ()
    assert reasons(None) == ("CLEAN_UNIVERSE_GATE_EVIDENCE_MISSING",)
    assert reasons({}) == ("CLEAN_UNIVERSE_GATE_EVIDENCE_MISSING",)
    assert reasons({**_gate(), "schema_version": "other"}) == (
        "CLEAN_UNIVERSE_GATE_EVIDENCE_MISSING",
    )
    only_etf = {"schema_version": "clean-universe-gate-v1", "universes": {"etf": {"passed": True}}}
    assert reasons(only_etf) == ("CLEAN_UNIVERSE_GATE_EVIDENCE_MISSING",)
    assert reasons(_gate(largecap=False)) == ("CLEAN_UNIVERSE_GATE_FAILED",)
    assert reasons(_gate(etf="true")) == ("CLEAN_UNIVERSE_GATE_FAILED",)


def _shadow(**overrides: object) -> ShadowComparison:
    values: dict[str, object] = {
        "challenger_trades": 250,
        "challenger_average_r": Decimal("0.30"),
        "base_average_r": Decimal("0.20"),
        "challenger_drawdown": Decimal("0.05"),
        "base_drawdown": Decimal("0.03"),
        "challenger_profit_factor": Decimal("1.4"),
        "challenger_profit_factor_unbounded": False,
        "challenger_return": Decimal("0.12"),
        "core_only_return": Decimal("0.12"),
    }
    values.update(overrides)
    return ShadowComparison(**values)  # type: ignore[arg-type]


def test_shadow_envelope_boundaries() -> None:
    assert autopilot.shadow_rejection_reasons(_shadow()) == ()
    assert autopilot.shadow_rejection_reasons(_shadow(challenger_trades=249)) == (
        "SHADOW_CHALLENGER_TRADES_INSUFFICIENT",
    )
    assert autopilot.shadow_rejection_reasons(_shadow(challenger_trades=12)) == (
        "SHADOW_CHALLENGER_TRADES_INSUFFICIENT",
    )
    assert autopilot.shadow_rejection_reasons(
        _shadow(challenger_average_r=Decimal("0.29"))
    ) == ("SHADOW_CHALLENGER_AVERAGE_R_IMPROVEMENT_INSUFFICIENT",)
    assert autopilot.shadow_rejection_reasons(
        _shadow(challenger_average_r=Decimal("0.14"), base_average_r=Decimal("0.01"))
    ) == ("SHADOW_CHALLENGER_AVERAGE_R_BELOW_MINIMUM",)
    assert autopilot.shadow_rejection_reasons(
        _shadow(challenger_drawdown=Decimal("0.0501"))
    ) == ("SHADOW_CHALLENGER_DRAWDOWN_DEGRADED",)
    assert autopilot.shadow_rejection_reasons(
        _shadow(base_average_r=None, challenger_average_r=Decimal("0.15"))
    ) == ()
    assert autopilot.shadow_rejection_reasons(_shadow(challenger_average_r=None)) == (
        "SHADOW_CHALLENGER_AVERAGE_R_UNAVAILABLE",
    )
    assert autopilot.shadow_rejection_reasons(
        _shadow(challenger_profit_factor=Decimal("0.99"))
    ) == ("SHADOW_CHALLENGER_PROFIT_FACTOR_BELOW_MINIMUM",)
    assert autopilot.shadow_rejection_reasons(
        _shadow(challenger_profit_factor=None, challenger_profit_factor_unbounded=True)
    ) == ()
    assert autopilot.shadow_rejection_reasons(
        _shadow(challenger_return=Decimal("0.1199"))
    ) == ("SHADOW_CHALLENGER_BELOW_CORE_ONLY",)
    assert autopilot.shadow_rejection_reasons(_shadow(core_only_return=None)) == (
        "SHADOW_CHALLENGER_CORE_ONLY_BENCHMARK_UNAVAILABLE",
    )


def _periods(**overrides: object) -> dict[str, object]:
    values: dict[str, object] = {
        "trades": 260, "average_r": "0.22", "profit_factor": "1.31",
        "winning_trades": 80, "losing_trades": 180, "maximum_drawdown": "0.04",
    }
    values.update(overrides)
    return values


def test_replay_promotion_needs_bar_and_clean_universe_gate() -> None:
    def reasons(**kw: object) -> tuple[str, ...]:
        values: dict[str, object] = {
            "status": "QUALIFIED", "reason_codes": (), "challenger": _periods(),
            "base": _periods(trades=240, average_r="0.05"), "clean_universe_gate": _gate(),
        }
        values.update(kw)
        return autopilot.replay_promotion_reasons(**values)  # type: ignore[arg-type]

    assert reasons() == ()
    assert reasons(clean_universe_gate=None) == ("CLEAN_UNIVERSE_GATE_EVIDENCE_MISSING",)
    assert reasons(clean_universe_gate=_gate(largecap=False)) == ("CLEAN_UNIVERSE_GATE_FAILED",)
    assert reasons(status="INCOMPLETE",
                   reason_codes=("BOUNDED_RESEARCH_REPLAY_NON_PROMOTABLE",)) == (
        "REPLAY_NOT_QUALIFIED",
    )
    # A prod-shaped QUALIFIED replay (>= 30 trades) is far below the bar.
    assert reasons(challenger=_periods(trades=34, average_r="0.2"), clean_universe_gate=None) == (
        "REPLAY_CHALLENGER_TRADES_INSUFFICIENT",
        "CLEAN_UNIVERSE_GATE_EVIDENCE_MISSING",
    )
    assert reasons(challenger=_periods(average_r="0.14")) == (
        "REPLAY_CHALLENGER_AVERAGE_R_BELOW_MINIMUM",
        "REPLAY_CHALLENGER_AVERAGE_R_IMPROVEMENT_INSUFFICIENT",
    )
    assert reasons(challenger=_periods(profit_factor="0.98")) == (
        "REPLAY_CHALLENGER_PROFIT_FACTOR_BELOW_MINIMUM",
    )
    assert reasons(challenger=_periods(profit_factor=None, losing_trades=0)) == ()
    assert reasons(challenger=_periods(profit_factor=None)) == (
        "REPLAY_CHALLENGER_PROFIT_FACTOR_UNAVAILABLE",
    )
    with pytest.raises(ValueError):
        reasons(challenger=_periods(trades="260"))
    with pytest.raises(ValueError):
        reasons(challenger=_periods(average_r="NaN"))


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
