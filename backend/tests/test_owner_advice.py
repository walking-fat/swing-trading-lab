"""T3b owner emails: short BUY/withdrawal/EXIT templates and ASSUMED exit lifecycle."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from swing_trading_assistant.owner_advice import (
    AdviceEvent,
    Bar,
    nth_session,
    render_buy_email,
    render_exit_email,
    render_withdrawal_email,
    simulate_assumed_position,
)

ALLOCATION_ID = uuid.UUID("12345678-1234-5678-1234-567812345678")


def _opportunity(**values: Any) -> dict[str, Any]:
    return {
        "symbol": "NVDA", "entry_trigger": "100", "maximum_entry": "101",
        "initial_stop": "96", "pullback_low": "95.5", "fixed_signal_atr14": "2",
        "exit_policy": "trend-pullback-v1-conditional-exits",
        "strategy_version": "paper-v5", "signal_session": "2026-10-01",
        "entry_windows": [
            {"opens_at": "2026-10-02T13:30:00+00:00", "closes_at": "2026-10-02T20:00:00+00:00"},
            {"opens_at": "2026-10-05T13:30:00+00:00", "closes_at": "2026-10-05T20:00:00+00:00"},
        ],
        "expires_at": "2026-10-05T20:00:00+00:00", **values,
    }


def _allocation(**values: Any) -> dict[str, Any]:
    return {
        "id": ALLOCATION_ID, "symbol": "NVDA", "reserved_cash": Decimal("2525"),
        "reserved_risk": Decimal("125"),
        "source": {"opportunity": _opportunity(**values), "quantity": 25}, "state": "RESERVED",
    }


def _bar(day: str, o: str, h: str, low: str, c: str) -> Bar:
    return Bar(date.fromisoformat(day), Decimal(o), Decimal(h), Decimal(low), Decimal(c))


LAB_FIRST_LINE = (
    "Lab signal from the Paper strategy, which has no demonstrated edge on clean data "
    "(strategy plan 2026-10-02). Executing it is your choice; the caps below are unchanged."
)


def test_buy_email_subject_and_at_most_ten_lines_with_full_exit_plan() -> None:
    subject, body = render_buy_email(_allocation())
    assert subject == "[Swing] LAB signal (unproven): BUY NVDA ≤ 101"
    lines = body.splitlines()
    assert len(lines) <= 10
    assert lines[0] == LAB_FIRST_LINE
    assert lines[1].startswith("Entry: 100-101 USD")
    assert "25 shares = $2525.00" in lines[2] and "$5,000/$100" in lines[2]
    assert "Stop: 96" in body and "GTC stop at Robinhood" in body
    assert "sell half at 106.00" in body  # 100 + 1.5 * (100 - 96)
    assert "Exit date: 2026-10-15" in body  # session 10 counting 10-02 as session 1
    assert "expires" in body


def test_buy_email_is_the_pre_label_mail_with_only_the_lab_line_added() -> None:
    """Ledger N-05/R-01: only the subject prefix and first line change; every field stays."""
    subject, body = render_buy_email(_allocation())
    lines = body.splitlines()
    assert lines[0] == LAB_FIRST_LINE
    assert lines[1:] == [
        "Entry: 100-101 USD (buy-stop at 100; never above 101), from Fri 10-02 06:30 PT",
        "Size: 25 shares = $2525.00 at max, planned risk $125.00 (USD 100k basis; "
        "$5,000/$100 each, $15,000/$300 total, 3 slots)",
        "Stop: 96 - place immediately as a GTC stop at Robinhood after the fill",
        "Partial profit: sell half at 106.00 (+1.5R from entry), then stop to at least entry",
        "Exit date: 2026-10-15 by 15:45 ET (session 10) if still held",
        "Recommendation expires Mon 10-05 13:00 PT; skip if above 101, below "
        "pullback low 95.5, or close < SMA50",
        "Ref 12345678; paper-v5 Paper signal 2026-10-01. Exit alerts follow "
        "(assumed fill at 100).",
    ]
    assert subject.removeprefix("[Swing] LAB signal (unproven): ") == "BUY NVDA ≤ 101"


def test_conditional_hold_buy_email_names_reassess_and_hard_exit() -> None:
    _, body = render_buy_email(_allocation(exit_policy="conditional-hold-v1"))
    assert "Reassess 2026-10-15 (session 10); hard exit 2026-10-22" in body


def test_withdrawal_is_one_line() -> None:
    subject, body = render_withdrawal_email(_allocation(), "EXPIRED_EXECUTION_UNKNOWN")
    assert subject == "[Swing] LAB signal (unproven): EXPIRED NVDA"
    assert body == (
        "NVDA recommendation (ref 12345678) expired: do not enter from the earlier email."
    )
    subject, body = render_withdrawal_email(_allocation(), "EVIDENCE_OR_BUDGET_CHANGED")
    assert subject == "[Swing] LAB signal (unproven): WITHDRAWN NVDA"
    assert body == (
        "NVDA recommendation (ref 12345678) withdrawn: do not enter from the earlier email."
    )


def test_nth_session_skips_weekends_and_holidays() -> None:
    assert nth_session(date(2026, 11, 20), 5) == date(2026, 11, 27)  # skips 11-26


def test_stop_hit_after_assumed_fill() -> None:
    bars = [_bar("2026-10-02", "99", "100.5", "98", "100"),
            _bar("2026-10-05", "99", "99.5", "95", "95.5")]
    events = simulate_assumed_position(_opportunity(), 25, bars, today=date(2026, 10, 6))
    assert [event.code for event in events] == ["ENTERED", "STOP_HIT"]
    assert events[0].price == Decimal("100")
    assert events[1].price == Decimal("96") and events[1].quantity == 25


def test_partial_profit_then_runner_stop_and_gap_fill_at_open() -> None:
    bars = [_bar("2026-10-02", "100.5", "102", "100", "101"),  # gap fill at open 100.5
            _bar("2026-10-05", "101", "107.5", "100.8", "107"),  # +1.5R = 107.25
            _bar("2026-10-06", "106", "107", "101.5", "101.8")]  # runner stop 107-4=103
    events = simulate_assumed_position(_opportunity(), 25, bars, today=date(2026, 10, 8))
    codes = [event.code for event in events]
    assert codes == ["ENTERED", "PARTIAL_PROFIT", "STOP_HIT"]
    partial = events[1]
    assert partial.price == Decimal("107.25") and partial.quantity == 12
    assert partial.remaining == 13 and partial.stop_after == Decimal("100.5")
    assert events[2].quantity == 13 and events[2].price == Decimal("103")


def test_time_exit_on_session_ten_for_fixed_policy_and_extension_for_conditional() -> None:
    days = ["2026-10-02", "2026-10-05", "2026-10-06", "2026-10-07", "2026-10-08",
            "2026-10-09", "2026-10-12", "2026-10-13", "2026-10-14"]
    closes = ["100.5", "101", "101.5", "102", "102.5", "103", "103.5", "104", "104.5"]
    bars = [_bar(d, "100", str(Decimal(c) + 1), "99", c) for d, c in zip(days, closes, strict=True)]
    fixed = simulate_assumed_position(_opportunity(), 25, bars, today=date(2026, 10, 15))
    assert [event.code for event in fixed] == ["ENTERED", "TIME_EXIT"]
    assert fixed[-1].session == date(2026, 10, 15) and fixed[-1].quantity == 25
    early = simulate_assumed_position(_opportunity(), 25, bars[:-1], today=date(2026, 10, 14))
    assert [event.code for event in early] == ["ENTERED"]
    conditional = simulate_assumed_position(
        _opportunity(exit_policy="conditional-hold-v1"), 25, bars, today=date(2026, 10, 15)
    )
    # Six rising closes, rising SMA5 and >= +0.5R: extension, no exit on day 10.
    assert [event.code for event in conditional] == ["ENTERED"]


def test_not_filled_when_range_never_reached() -> None:
    bars = [_bar("2026-10-02", "98", "99", "97", "98"), _bar("2026-10-05", "98", "99", "97", "98")]
    events = simulate_assumed_position(_opportunity(), 25, bars, today=date(2026, 10, 6))
    assert [event.code for event in events] == ["NOT_FILLED"]


def test_exit_email_is_short_and_says_ignore_if_not_bought() -> None:
    event = AdviceEvent("PARTIAL_PROFIT", date(2026, 10, 5), Decimal("106"), 12, 13,
                        Decimal("100"), "high 106.8 >= +1.5R 106")
    subject, body = render_exit_email("NVDA", event, current_price=Decimal("106.2"),
                                      allocation_id=ALLOCATION_ID)
    assert subject == "[Swing] EXIT NVDA: partial-profit level reached"
    assert "Sell half (12 shares) and move the GTC stop to 100.00" in body
    assert "Current price: 106.20" in body
    assert "ignore if you didn't buy" in body and "ASSUMED" in body
    assert len(body.splitlines()) <= 6
    stop = AdviceEvent("STOP_HIT", date(2026, 10, 5), Decimal("96"), 25, 0, None, "x")
    assert render_exit_email("NVDA", stop, current_price=Decimal("95"),
                             allocation_id=ALLOCATION_ID)[0] == "[Swing] EXIT NVDA: stop hit"


def test_exit_advice_is_deduplicated_per_allocation_and_event(monkeypatch) -> None:
    from swing_trading_assistant import notifier
    from swing_trading_assistant.notifier import PostgresNotificationRepository

    now = datetime(2026, 10, 6, 22, tzinfo=UTC)
    event = AdviceEvent("STOP_HIT", date(2026, 10, 5), Decimal("96"), 25, 0, None, "x")
    old = AdviceEvent("PARTIAL_PROFIT", date(2026, 9, 1), Decimal("96"), 25, 0, None, "x")
    monkeypatch.setattr(notifier, "record_assumed_advice", lambda session, now: [
        (_allocation(), event, Decimal("95")), (_allocation(), old, Decimal("95")),
    ])
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(PostgresNotificationRepository, "_insert_notification",
                        staticmethod(lambda _session, **values: calls.append(values) or 1))

    class _Factory:
        def begin(self) -> Any:
            from contextlib import nullcontext
            return nullcontext(object())

    repository = PostgresNotificationRepository(_Factory())  # type: ignore[arg-type]
    assert repository.enqueue_owner_exit_advice(
        recipient_hash="r" * 64, not_before=now, now=now) == 1
    assert calls[0]["dedupe_key"] == f"owner-exit:{ALLOCATION_ID}:STOP_HIT:{'r' * 64}"
    assert calls[0]["source_type"] == "OWNER_EXIT_ADVICE"
