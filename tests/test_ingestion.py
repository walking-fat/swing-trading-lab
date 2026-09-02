import unittest
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from swing_trading_assistant.ingestion import (
    BarIngestionError,
    MarketSession,
    normalize_market_calendar,
    normalize_massive_daily_bars,
)
from swing_trading_assistant.providers import MassiveDailyBarsResponse


class IngestionTest(unittest.TestCase):
    def test_calendar_uses_exchange_timezone_and_preserves_half_day(self) -> None:
        sessions = normalize_market_calendar(
            [{"date": "2025-11-28", "open": "09:30", "close": "13:00"}]
        )
        self.assertEqual(sessions[0].open_at, datetime(2025, 11, 28, 14, 30, tzinfo=UTC))
        self.assertEqual(sessions[0].close_at, datetime(2025, 11, 28, 18, 0, tzinfo=UTC))

    def test_missing_expected_bar_fails_closed(self) -> None:
        session = MarketSession(
            date(2025, 1, 2),
            datetime(2025, 1, 2, 14, 30, tzinfo=UTC),
            datetime(2025, 1, 2, 21, 0, tzinfo=UTC),
        )
        response = MassiveDailyBarsResponse("SPY", "OK", (), {"status": "OK"})
        with self.assertRaisesRegex(BarIngestionError, "Missing 1"):
            normalize_massive_daily_bars(
                response,
                expected_sessions=(session,),
                ingested_at=session.close_at + timedelta(minutes=20),
            )

    def test_close_plus_twenty_minutes_is_inclusive(self) -> None:
        session = MarketSession(
            date(2025, 1, 2),
            datetime(2025, 1, 2, 14, 30, tzinfo=UTC),
            datetime(2025, 1, 2, 21, 0, tzinfo=UTC),
        )
        timestamp = int(datetime(2025, 1, 2, 5, 0, tzinfo=UTC).timestamp() * 1000)
        response = MassiveDailyBarsResponse(
            "SPY",
            "OK",
            ({"t": timestamp, "o": "100", "h": "102", "l": "99", "c": "101", "v": 1},),
            {"status": "OK"},
        )
        result = normalize_massive_daily_bars(
            response,
            expected_sessions=(session,),
            ingested_at=session.close_at + timedelta(minutes=20),
        )
        self.assertEqual(result[0].bar.close, Decimal("101"))
        with self.assertRaisesRegex(BarIngestionError, "required delay"):
            normalize_massive_daily_bars(
                response,
                expected_sessions=(session,),
                ingested_at=session.close_at + timedelta(minutes=19, seconds=59),
            )

    def test_inconsistent_ohlc_is_rejected(self) -> None:
        session = MarketSession(
            date(2025, 1, 2),
            datetime(2025, 1, 2, 14, 30, tzinfo=UTC),
            datetime(2025, 1, 2, 21, 0, tzinfo=UTC),
        )
        timestamp = int(datetime(2025, 1, 2, 5, 0, tzinfo=UTC).timestamp() * 1000)
        response = MassiveDailyBarsResponse(
            "SPY",
            "OK",
            ({"t": timestamp, "o": 100, "h": 99, "l": 98, "c": 101, "v": 1},),
            {"status": "OK"},
        )
        with self.assertRaisesRegex(BarIngestionError, "range"):
            normalize_massive_daily_bars(
                response,
                expected_sessions=(session,),
                ingested_at=session.close_at + timedelta(minutes=20),
            )

    def test_non_finite_values_are_rejected(self) -> None:
        session = MarketSession(
            date(2025, 1, 2),
            datetime(2025, 1, 2, 14, 30, tzinfo=UTC),
            datetime(2025, 1, 2, 21, 0, tzinfo=UTC),
        )
        timestamp = int(datetime(2025, 1, 2, 5, 0, tzinfo=UTC).timestamp() * 1000)
        response = MassiveDailyBarsResponse(
            "SPY",
            "OK",
            ({"t": timestamp, "o": "NaN", "h": 102, "l": 99, "c": 101, "v": 1},),
            {"status": "OK"},
        )
        with self.assertRaisesRegex(BarIngestionError, "finite"):
            normalize_massive_daily_bars(
                response,
                expected_sessions=(session,),
                ingested_at=session.close_at + timedelta(minutes=20),
            )
