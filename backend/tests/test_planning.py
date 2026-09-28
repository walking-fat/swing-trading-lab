import unittest
from dataclasses import FrozenInstanceError
from datetime import UTC, date, datetime
from decimal import Decimal

from swing_trading_assistant.ingestion import MarketSession
from swing_trading_assistant.planning import PortfolioSnapshot, build_paper_trade_plan
from swing_trading_assistant.portfolio_policy import LEGACY_12_SLOT_POLICY
from swing_trading_assistant.strategy.champion_v1 import Regime, SignalCandidate
from swing_trading_assistant.strategy.champion_v1.identity import (
    PARAMETER_HASH,
    STRATEGY_VERSION,
)


def _candidate() -> SignalCandidate:
    return SignalCandidate(
        pivot_session=date(2025, 3, 6),
        signal_session=date(2025, 3, 7),
        pivot_high=Decimal("100"),
        pullback_low=Decimal("95"),
        pullback_depth=Decimal("0.05"),
        atr14=Decimal("2"),
        confirmation_count=3,
        confirmation_predicates=(True, True, True),
        entry_trigger=Decimal("99.01"),
        maximum_entry=Decimal("100.00"),
        initial_stop=Decimal("94.50"),
    )


class PlanningTest(unittest.TestCase):
    def test_exit_lifecycle_is_deeply_immutable(self) -> None:
        sessions = (
            MarketSession(
                date(2025, 3, 10),
                datetime(2025, 3, 10, 13, 30, tzinfo=UTC),
                datetime(2025, 3, 10, 20, 0, tzinfo=UTC),
            ),
            MarketSession(
                date(2025, 3, 11),
                datetime(2025, 3, 11, 13, 30, tzinfo=UTC),
                datetime(2025, 3, 11, 20, 0, tzinfo=UTC),
            ),
        )
        plan = build_paper_trade_plan(
            symbol="TEST",
            candidate=_candidate(),
            regime=Regime.GREEN,
            portfolio=PortfolioSnapshot(Decimal("20000"), Decimal("20000")),
            activation_sessions=sessions,
        )
        assert plan is not None
        with self.assertRaises(FrozenInstanceError):
            plan.exit_lifecycle.initial_protection = "MUTATED"  # type: ignore[misc]

    def test_plan_uses_next_exchange_sessions_and_never_submits(self) -> None:
        monday = MarketSession(
            date(2025, 3, 10),
            datetime(2025, 3, 10, 13, 30, tzinfo=UTC),
            datetime(2025, 3, 10, 20, 0, tzinfo=UTC),
        )
        tuesday = MarketSession(
            date(2025, 3, 11),
            datetime(2025, 3, 11, 13, 30, tzinfo=UTC),
            datetime(2025, 3, 11, 20, 0, tzinfo=UTC),
        )
        plan = build_paper_trade_plan(
            symbol="TEST",
            candidate=_candidate(),
            regime=Regime.GREEN,
            portfolio=PortfolioSnapshot(Decimal("20000"), Decimal("20000")),
            activation_sessions=(monday, tuesday),
        )
        self.assertIsNotNone(plan)
        assert plan is not None
        self.assertEqual(plan.valid_from, datetime(2025, 3, 10, 13, 45, tzinfo=UTC))
        self.assertEqual(plan.expires_at, datetime(2025, 3, 11, 19, 45, tzinfo=UTC))
        self.assertEqual(plan.state, "PUBLISHED_NO_SUBMISSION")
        # Paper data-volume sizing (15-v2): 0.5% risk doubles the legacy size.
        self.assertEqual(plan.quantity, 17)
        self.assertEqual(plan.portfolio_policy_version, "champion-paper-research-15-v2")
        legacy = build_paper_trade_plan(
            symbol="TEST",
            candidate=_candidate(),
            regime=Regime.GREEN,
            portfolio=PortfolioSnapshot(Decimal("20000"), Decimal("20000")),
            activation_sessions=(monday, tuesday),
            policy=LEGACY_12_SLOT_POLICY,
        )
        assert legacy is not None
        self.assertEqual(legacy.quantity, 8)
        self.assertEqual(legacy.portfolio_policy_version, "champion-paper-research-12-v1")
        self.assertEqual(legacy.risk_budget, Decimal("50.0000"))
        self.assertNotEqual(legacy.decision_hash, plan.decision_hash)
        self.assertEqual(plan.strategy_version, "1.3.0")
        self.assertEqual(STRATEGY_VERSION, "1.3.0")
        self.assertEqual(len(PARAMETER_HASH), 64)

    def test_yellow_regime_only_reduces_size(self) -> None:
        sessions = (
            MarketSession(
                date(2025, 1, 2),
                datetime(2025, 1, 2, 14, 30, tzinfo=UTC),
                datetime(2025, 1, 2, 21, 0, tzinfo=UTC),
            ),
            MarketSession(
                date(2025, 1, 3),
                datetime(2025, 1, 3, 14, 30, tzinfo=UTC),
                datetime(2025, 1, 3, 21, 0, tzinfo=UTC),
            ),
        )
        green = build_paper_trade_plan(
            symbol="TEST",
            candidate=_candidate(),
            regime=Regime.GREEN,
            portfolio=PortfolioSnapshot(Decimal("20000"), Decimal("20000")),
            activation_sessions=sessions,
        )
        yellow = build_paper_trade_plan(
            symbol="TEST",
            candidate=_candidate(),
            regime=Regime.YELLOW,
            portfolio=PortfolioSnapshot(Decimal("20000"), Decimal("20000")),
            activation_sessions=sessions,
        )
        assert green is not None and yellow is not None
        self.assertLessEqual(yellow.quantity, green.quantity)
        self.assertEqual(yellow.quantity, 8)

    def test_second_session_half_day_expires_at_exchange_close(self) -> None:
        sessions = (
            MarketSession(
                date(2025, 11, 26),
                datetime(2025, 11, 26, 14, 30, tzinfo=UTC),
                datetime(2025, 11, 26, 21, 0, tzinfo=UTC),
            ),
            MarketSession(
                date(2025, 11, 28),
                datetime(2025, 11, 28, 14, 30, tzinfo=UTC),
                datetime(2025, 11, 28, 18, 0, tzinfo=UTC),
            ),
        )
        plan = build_paper_trade_plan(
            symbol="TEST",
            candidate=_candidate(),
            regime=Regime.GREEN,
            portfolio=PortfolioSnapshot(Decimal("20000"), Decimal("20000")),
            activation_sessions=sessions,
        )
        assert plan is not None
        self.assertEqual(plan.expires_at, sessions[1].close_at)
