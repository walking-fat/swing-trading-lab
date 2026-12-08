"""Massive daily-bar stamps a few hours off New York midnight (2026-12-07)."""

import hashlib
import json
import logging
import unittest
from datetime import UTC, date, datetime, timedelta
from typing import Any
from unittest import mock

from swing_trading_assistant import execution_diagnostics
from swing_trading_assistant.history_backfill import contiguous_tail
from swing_trading_assistant.ingestion import (
    BarIngestionError,
    MarketSession,
    normalize_massive_daily_bars,
)
from swing_trading_assistant.ingestion.daily_bars import (
    MASSIVE_BAR_STAMP_TOLERANCE,
    massive_bar_stamp,
)
from swing_trading_assistant.providers import MassiveDailyBarsResponse


def _ms(value: datetime) -> int:
    return int(value.timestamp() * 1000)


def _session(day: date, *, edt: bool = False) -> MarketSession:
    offset = 4 if edt else 5
    open_at = datetime(day.year, day.month, day.day, 9 + offset, 30, tzinfo=UTC)
    close_at = datetime(day.year, day.month, day.day, 16 + offset, 0, tzinfo=UTC)
    return MarketSession(day, open_at, close_at)


def _bar(stamp: datetime, close: str = "101") -> dict[str, Any]:
    return {"t": _ms(stamp), "o": "100", "h": "102", "l": "99", "c": close, "v": 1000}


def _response(*bars: dict[str, Any]) -> MassiveDailyBarsResponse:
    return MassiveDailyBarsResponse("QQQ", "DELAYED", tuple(bars), {"status": "DELAYED"})


DEC_03, DEC_04, DEC_07 = date(2026, 12, 3), date(2026, 12, 4), date(2026, 12, 7)
SESSIONS = (_session(DEC_03), _session(DEC_04), _session(DEC_07))
INGESTED = SESSIONS[-1].close_at + timedelta(hours=1)
NORMAL = (
    _bar(datetime(2026, 12, 3, 5, tzinfo=UTC)),
    _bar(datetime(2026, 12, 4, 5, tzinfo=UTC)),
)


class MassiveBarStampTest(unittest.TestCase):
    def test_observed_0200z_stamp_maps_to_its_session_and_keeps_raw_data(self) -> None:
        raw = _bar(datetime(2026, 12, 7, 2, tzinfo=UTC), close="102")
        bars = normalize_massive_daily_bars(
            _response(*NORMAL, raw), expected_sessions=SESSIONS, ingested_at=INGESTED
        )
        self.assertEqual([item.bar.session for item in bars], [DEC_03, DEC_04, DEC_07])
        latest = bars[-1]
        self.assertEqual(latest.provider_timestamp, datetime(2026, 12, 7, 2, tzinfo=UTC))
        canonical = json.dumps(raw, sort_keys=True, separators=(",", ":"))
        self.assertEqual(latest.raw_content_hash, hashlib.sha256(canonical.encode()).hexdigest())

    def test_exact_midnight_stamp_is_unchanged(self) -> None:
        stamp = massive_bar_stamp(_ms(datetime(2026, 12, 7, 5, tzinfo=UTC)))
        self.assertEqual(stamp.session_date, DEC_07)
        self.assertFalse(stamp.tolerance_mapped)
        bars = normalize_massive_daily_bars(
            _response(*NORMAL, _bar(datetime(2026, 12, 7, 5, tzinfo=UTC))),
            expected_sessions=SESSIONS,
            ingested_at=INGESTED,
        )
        self.assertEqual(bars[-1].provider_timestamp, datetime(2026, 12, 7, 5, tzinfo=UTC))

    def test_stamp_outside_window_still_fails_closed(self) -> None:
        # 17:00 ET Sunday: seven hours before Monday midnight.
        outside = datetime(2026, 12, 6, 22, tzinfo=UTC)
        self.assertEqual(massive_bar_stamp(_ms(outside)).session_date, date(2026, 12, 6))
        with self.assertRaisesRegex(BarIngestionError, "first missing session: 2026-12-07"):
            normalize_massive_daily_bars(
                _response(*NORMAL, _bar(outside)),
                expected_sessions=SESSIONS,
                ingested_at=INGESTED,
            )

    def test_window_edges(self) -> None:
        midnight = datetime(2026, 12, 7, 5, tzinfo=UTC)
        inside = massive_bar_stamp(_ms(midnight - MASSIVE_BAR_STAMP_TOLERANCE))
        self.assertEqual((inside.session_date, inside.tolerance_mapped), (DEC_07, True))
        after = massive_bar_stamp(_ms(midnight + MASSIVE_BAR_STAMP_TOLERANCE))
        self.assertEqual((after.session_date, after.tolerance_mapped), (DEC_07, True))
        before = massive_bar_stamp(
            _ms(midnight - MASSIVE_BAR_STAMP_TOLERANCE - timedelta(minutes=1))
        )
        self.assertEqual((before.session_date, before.tolerance_mapped), (date(2026, 12, 6), False))

    def test_two_raw_bars_for_one_session_raise(self) -> None:
        with self.assertRaisesRegex(BarIngestionError, "Duplicate Massive bar: 2026-12-07"):
            normalize_massive_daily_bars(
                _response(
                    *NORMAL,
                    _bar(datetime(2026, 12, 7, 5, tzinfo=UTC)),
                    _bar(datetime(2026, 12, 7, 2, tzinfo=UTC)),
                ),
                expected_sessions=SESSIONS,
                ingested_at=INGESTED,
            )

    def test_daylight_time_midnight_and_shifted_stamp(self) -> None:
        jul_02, jul_06 = date(2026, 7, 2), date(2026, 7, 6)
        sessions = (_session(jul_02, edt=True), _session(jul_06, edt=True))
        ingested = sessions[-1].close_at + timedelta(hours=1)
        exact = massive_bar_stamp(_ms(datetime(2026, 7, 6, 4, tzinfo=UTC)))
        self.assertEqual((exact.session_date, exact.tolerance_mapped), (jul_06, False))
        bars = normalize_massive_daily_bars(
            _response(
                _bar(datetime(2026, 7, 2, 4, tzinfo=UTC)),
                # 21:00 EDT Sunday, three hours before Monday midnight.
                _bar(datetime(2026, 7, 6, 1, tzinfo=UTC)),
            ),
            expected_sessions=sessions,
            ingested_at=ingested,
        )
        self.assertEqual([item.bar.session for item in bars], [jul_02, jul_06])

    def test_weekend_dates_stay_skipped_and_never_shift_back_to_friday(self) -> None:
        sessions = (_session(DEC_04),)
        ingested = sessions[0].close_at + timedelta(hours=1)
        # A Saturday-midnight bar is not a session: skipped, Friday still used.
        bars = normalize_massive_daily_bars(
            _response(
                _bar(datetime(2026, 12, 4, 5, tzinfo=UTC)),
                _bar(datetime(2026, 12, 5, 5, tzinfo=UTC)),
            ),
            expected_sessions=sessions,
            ingested_at=ingested,
        )
        self.assertEqual([item.bar.session for item in bars], [DEC_04])
        # 21:00 ET Friday is nearest Saturday midnight: never assigned to Friday.
        with self.assertRaisesRegex(BarIngestionError, "first missing session: 2026-12-04"):
            normalize_massive_daily_bars(
                _response(_bar(datetime(2026, 12, 5, 2, tzinfo=UTC))),
                expected_sessions=sessions,
                ingested_at=ingested,
            )

    def test_close_delay_still_uses_session_close(self) -> None:
        with self.assertRaisesRegex(BarIngestionError, "2026-12-07 is not complete"):
            normalize_massive_daily_bars(
                _response(*NORMAL, _bar(datetime(2026, 12, 7, 2, tzinfo=UTC))),
                expected_sessions=SESSIONS,
                ingested_at=SESSIONS[-1].close_at + timedelta(minutes=19),
            )

    def test_tolerated_stamp_emits_symbol_free_diagnostic_and_log(self) -> None:
        lines: list[str] = []
        name = "swing_trading_assistant.ingestion.daily_bars"
        with (
            # Alembic's fileConfig in migration tests disables existing loggers.
            mock.patch.object(logging.getLogger(name), "disabled", False),
            self.assertLogs(name, "WARNING") as logs,
            execution_diagnostics.cycle(lines.append),
        ):
            normalize_massive_daily_bars(
                _response(*NORMAL, _bar(datetime(2026, 12, 7, 2, 1, tzinfo=UTC))),
                expected_sessions=SESSIONS,
                ingested_at=INGESTED,
            )
        records = [json.loads(line) for line in lines]
        mapped = [item for item in records if item.get("reason") == "BAR_STAMP_TOLERANCE_MAPPED"]
        self.assertEqual(len(mapped), 1)
        self.assertEqual(mapped[0]["provider"], "massive")
        self.assertEqual(mapped[0]["symbol"], "PORTFOLIO")
        self.assertIn("MASSIVE_BAR_STAMP_TOLERANCE_MAPPED bars=1", logs.output[0])
        self.assertIn("latest_session=2026-12-07", logs.output[0])
        self.assertNotIn("QQQ", logs.output[0])

    def test_exact_stamps_emit_nothing(self) -> None:
        lines: list[str] = []
        with execution_diagnostics.cycle(lines.append):
            normalize_massive_daily_bars(
                _response(*NORMAL, _bar(datetime(2026, 12, 7, 5, tzinfo=UTC))),
                expected_sessions=SESSIONS,
                ingested_at=INGESTED,
            )
        self.assertNotIn("BAR_STAMP_TOLERANCE_MAPPED", "".join(lines))

    def test_backfill_tail_uses_the_same_session_rule(self) -> None:
        response = _response(*NORMAL, _bar(datetime(2026, 12, 7, 2, tzinfo=UTC)))
        self.assertEqual(contiguous_tail(response, SESSIONS), SESSIONS)

    def test_unreadable_stamp_fails_closed(self) -> None:
        bad = {**_bar(datetime(2026, 12, 7, 5, tzinfo=UTC)), "t": True}
        with self.assertRaisesRegex(BarIngestionError, "Invalid Massive daily bar"):
            normalize_massive_daily_bars(
                _response(*NORMAL, bad), expected_sessions=SESSIONS, ingested_at=INGESTED
            )


if __name__ == "__main__":
    unittest.main()
