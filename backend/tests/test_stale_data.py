"""Owner decision 2: stale order-time data is a counted skip, never an incident."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from swing_trading_assistant import stale_data
from swing_trading_assistant.stale_data import StaleDataLedger

NOW = datetime(2026, 9, 29, 14, 0, tzinfo=UTC)


def test_quote_is_the_only_order_time_gate() -> None:
    assert stale_data.quote_is_fresh(
        bid=Decimal("10"), ask=Decimal("10.01"), quote_at=NOW - timedelta(seconds=5), now=NOW,
    )
    assert not stale_data.quote_is_fresh(
        bid=Decimal("10"), ask=Decimal("10.01"), quote_at=NOW - timedelta(seconds=5.001), now=NOW,
    )
    assert not stale_data.quote_is_fresh(
        bid=Decimal("10"), ask=Decimal("10.01"), quote_at=NOW + timedelta(seconds=1), now=NOW,
    )
    assert not stale_data.quote_is_fresh(
        bid=Decimal("10"), ask=Decimal("10"), quote_at=NOW, now=NOW,
    )
    assert stale_data.quote_midpoint(Decimal("10"), Decimal("10.02")) == Decimal("10.01")


def test_ledger_counts_deferrals_and_longest_duration_per_day() -> None:
    ledger = StaleDataLedger()
    ledger.begin_cycle()
    ledger.record_skip("ENTRY", "AAPL", "QUOTE_STALE", NOW)
    ledger.record_skip("EXIT", "MSFT", "QUOTE_STALE", NOW)
    assert ledger.cycle_skips() == (
        {"kind": "ENTRY", "symbol": "AAPL", "reason": "QUOTE_STALE"},
        {"kind": "EXIT", "symbol": "MSFT", "reason": "QUOTE_STALE"},
    )
    ledger.begin_cycle()
    ledger.record_skip("ENTRY", "AAPL", "QUOTE_STALE", NOW + timedelta(seconds=30))
    ledger.record_fresh("ENTRY", "AAPL", NOW + timedelta(seconds=60))
    ledger.record_fresh("EXIT", "XOM", NOW + timedelta(seconds=60))  # Never deferred.
    snapshot = ledger.snapshot(NOW + timedelta(seconds=90))
    assert snapshot["entries_deferred"] == 1
    assert snapshot["exits_deferred"] == 1
    assert snapshot["entry_skipped_cycles"] == 2
    assert snapshot["exit_skipped_cycles"] == 1
    assert snapshot["max_entry_deferral_seconds"] == 60.0
    # The MSFT exit deferral is still open and counts its current age.
    assert snapshot["max_exit_deferral_seconds"] == 90.0
    assert snapshot["open_deferrals"] == ["EXIT:MSFT"]
    assert snapshot["by_reason"] == {"QUOTE_STALE": 3}


def test_ledger_rolls_over_on_the_new_york_trading_day_and_ignores_unknown_values() -> None:
    ledger = StaleDataLedger()
    ledger.record_skip("ENTRY", "AAPL", "QUOTE_STALE", NOW)
    ledger.record_skip("ENTRY", "AAPL", "NOT_A_REASON", NOW)
    ledger.record_skip("SHORT", "AAPL", "QUOTE_STALE", NOW)
    next_day = ledger.snapshot(NOW + timedelta(days=1))
    assert next_day["day"] == "2026-09-30"
    assert next_day["entries_deferred"] == 0
    assert next_day["entry_skipped_cycles"] == 0


def test_worker_report_records_skipped_stale_data_without_changing_status() -> None:
    from swing_trading_assistant.worker import WorkerCycleReport, _with_stale_data

    report = WorkerCycleReport(
        mode="PAPER", status="IDLE", reason_codes=("NO_TRIGGERED_PLAN",), recovered_intents=0,
        claimed_new_intent=False, submission_attempted=False, review_states=(),
    )
    stale_data.LEDGER.begin_cycle()
    clean = _with_stale_data(report, NOW)
    assert clean.cycle_outcome == "IDLE"
    assert clean.reason_codes == ("NO_TRIGGERED_PLAN",)
    assert clean.stale_data is not None and clean.stale_data["cycle_skips"] == []

    stale_data.record_skip("ENTRY", "AAPL", "QUOTE_STALE", NOW)
    skipped = _with_stale_data(report, NOW)
    assert skipped.status == "IDLE"
    assert skipped.cycle_outcome == "SKIPPED_STALE_DATA"
    assert skipped.reason_codes == ("NO_TRIGGERED_PLAN", "SKIPPED_STALE_DATA")
    assert skipped.stale_data is not None
    assert skipped.stale_data["cycle_skips"] == [
        {"kind": "ENTRY", "symbol": "AAPL", "reason": "QUOTE_STALE"}
    ]
    stale_data.LEDGER.begin_cycle()
    stale_data.record_fresh("ENTRY", "AAPL", NOW)
