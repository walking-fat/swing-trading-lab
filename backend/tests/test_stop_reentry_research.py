from datetime import date, timedelta
from decimal import Decimal

from swing_trading_assistant.strategy.champion_v1.models import DailyBar
from swing_trading_assistant.strategy.stop_reentry_research import evaluate_stop_reentry


def bars():
    result = []
    for index, (low, high, close) in enumerate(
        [(90, 99, 95), (91, 98, 96), (92, 99, 98), (93, 101, 100)]
    ):
        result.append(
            DailyBar(
                date(2026, 9, 21) + timedelta(days=index),
                Decimal(close),
                Decimal(high),
                Decimal(low),
                Decimal(close),
                Decimal(1000),
            )
        )
    return result


def test_confirmation_is_bounded_research_only():
    values = bars()
    result = evaluate_stop_reentry(
        stop_session=date(2026, 9, 18),
        post_stop_bars=values,
        expected_sessions=tuple(b.session for b in values),
    )
    assert result.eligible_for_research
    assert result.execution_authority is False
    assert (
        evaluate_stop_reentry(
            stop_session=date(2026, 9, 18),
            post_stop_bars=values[:3],
            expected_sessions=tuple(b.session for b in values[:3]),
        ).reason
        == "COOLDOWN"
    )
    assert (
        evaluate_stop_reentry(
            stop_session=date(2026, 9, 18),
            post_stop_bars=values,
            expected_sessions=tuple(b.session for b in values),
            prior_reentry_count=1,
        ).reason
        == "REENTRY_ATTEMPT_LIMIT"
    )


def test_old_structure_or_duplicate_evidence_rejected():
    values = bars()
    assert (
        evaluate_stop_reentry(
            stop_session=values[0].session,
            post_stop_bars=values,
            expected_sessions=tuple(b.session for b in values),
        ).reason
        == "INVALID_POST_STOP_EVIDENCE"
    )
    assert evaluate_stop_reentry(
        stop_session=date(2026, 9, 18), post_stop_bars=values + values[-1:]
    ).reason == ("INVALID_POST_STOP_EVIDENCE")
    values[-1] = DailyBar(
        values[-1].session, Decimal(98), Decimal(99), Decimal(93), Decimal(98), Decimal(1000)
    )
    assert (
        evaluate_stop_reentry(
            stop_session=date(2026, 9, 18),
            post_stop_bars=values,
            expected_sessions=tuple(b.session for b in values),
        ).reason
        == "NO_NEW_STRUCTURE"
    )


def test_calendar_evidence_and_count_are_required():
    values = bars()
    common = dict(stop_session=date(2026, 9, 18), post_stop_bars=values)
    assert evaluate_stop_reentry(**common).reason == "INSUFFICIENT_CALENDAR_EVIDENCE"
    assert (
        evaluate_stop_reentry(
            **common, expected_sessions=tuple(b.session for b in values[:-1])
        ).reason
        == "INSUFFICIENT_CALENDAR_EVIDENCE"
    )
    for count in (-1, True, 0.0):
        assert (
            evaluate_stop_reentry(
                **common,
                expected_sessions=tuple(b.session for b in values),
                prior_reentry_count=count,
            ).reason
            == "INVALID_REENTRY_COUNT"
        )


def test_previous_low_must_exceed_all_earlier_lows():
    values = bars()
    values[0] = DailyBar(
        values[0].session, Decimal(95), Decimal(99), Decimal(92), Decimal(95), Decimal(1000)
    )
    assert (
        evaluate_stop_reentry(
            stop_session=date(2026, 9, 18),
            post_stop_bars=values,
            expected_sessions=tuple(b.session for b in values),
        ).reason
        == "NO_NEW_STRUCTURE"
    )
