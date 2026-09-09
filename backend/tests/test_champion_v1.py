import unittest
from datetime import date, timedelta
from decimal import Decimal

from swing_trading_assistant.strategy.champion_v1 import (
    DailyBar,
    Regime,
    effective_regime,
    evaluate,
    raw_regime,
    round_down_cent,
    round_up_cent,
)


def _bar(day: int, open_: str, high: str, low: str, close: str) -> DailyBar:
    return DailyBar(
        session=date(2025, 1, 1) + timedelta(days=day),
        open=Decimal(open_),
        high=Decimal(high),
        low=Decimal(low),
        close=Decimal(close),
        volume=Decimal("10000000"),
    )


class ChampionV1Test(unittest.TestCase):
    def test_price_rounding_is_directional(self) -> None:
        self.assertEqual(round_up_cent(Decimal("10.001")), Decimal("10.01"))
        self.assertEqual(round_down_cent(Decimal("10.009")), Decimal("10.00"))

    def test_raw_regime_boundaries(self) -> None:
        self.assertIs(raw_regime(5), Regime.GREEN)
        self.assertIs(raw_regime(4), Regime.GREEN)
        self.assertIs(raw_regime(3), Regime.YELLOW)
        self.assertIs(raw_regime(2), Regime.YELLOW)
        self.assertIs(raw_regime(1), Regime.RED)

    def test_insufficient_history_is_rejected(self) -> None:
        bars = [_bar(i, "100", "101", "99", "100") for i in range(209)]
        result = evaluate(bars, Regime.GREEN)
        self.assertIsNone(result.candidate)
        self.assertEqual(result.rejection_reasons, ("INSUFFICIENT_HISTORY",))

    def test_qualifying_pullback_produces_deterministic_candidate(self) -> None:
        bars = []
        for i in range(214):
            close = Decimal("100") + (Decimal(i) * Decimal("0.50"))
            bars.append(
                _bar(
                    i,
                    str(close - Decimal("0.40")),
                    str(close + Decimal("0.80")),
                    str(close - Decimal("0.80")),
                    str(close),
                )
            )
        bars.extend(
            [
                _bar(214, "207", "220", "206", "216"),
                _bar(215, "215", "218", "214", "216"),
                _bar(216, "214", "216", "211", "213"),
                _bar(217, "212", "214", "208", "212"),
                _bar(218, "211", "215", "210", "213"),
                _bar(219, "212", "217", "211", "216"),
            ]
        )

        result = evaluate(bars, Regime.GREEN)
        self.assertEqual(result.rejection_reasons, ())
        self.assertIsNotNone(result.candidate)
        assert result.candidate is not None
        self.assertEqual(result.candidate.pivot_high, Decimal("220"))
        self.assertEqual(result.candidate.pullback_low, Decimal("208"))
        self.assertEqual(result.candidate.confirmation_count, 3)
        self.assertEqual(result.candidate.entry_trigger, Decimal("217.01"))

        prefixed = [_bar(-5 + i, "90", "91", "89", "90") for i in range(5)] + bars
        repeated = evaluate(prefixed, Regime.GREEN)
        self.assertEqual(repeated.candidate, result.candidate)
        self.assertEqual(repeated.decision_snapshot, result.decision_snapshot)

    def test_invalid_bar_order_fails_closed(self) -> None:
        bars = [_bar(i, "100", "101", "99", "100") for i in range(210)]
        bars[-1] = _bar(208, "100", "101", "99", "100")
        result = evaluate(bars, Regime.GREEN)
        self.assertEqual(result.rejection_reasons, ("INVALID_BAR_ORDER",))

    def test_effective_regime_requires_two_confirming_sessions(self) -> None:
        sensors = []
        for index in range(201):
            close = Decimal("100") + Decimal(index)
            sensors.append(
                _bar(
                    index,
                    str(close - 1),
                    str(close + 1),
                    str(close - 2),
                    str(close),
                )
            )
        self.assertIsNone(effective_regime(sensors[:200], sensors[:200], sensors[:200]))
        self.assertIs(
            effective_regime(sensors, sensors, sensors),
            Regime.GREEN,
        )
