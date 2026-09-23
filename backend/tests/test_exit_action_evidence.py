"""Action evidence distinguishes source clocks without changing strategy triggers."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from swing_trading_assistant.execution.exit_evidence import ExitActionEvidence, ExitEvidenceAction

NOW = datetime(2026, 9, 23, 15, tzinfo=UTC)


def evidence(action=ExitEvidenceAction.MANDATORY_EXIT):
    return ExitActionEvidence(
        action=action,
        plan_decision_hash="a" * 64,
        symbol="TEST",
        evaluated_at=NOW,
        broker_observed_at=NOW,
        quote_at=NOW,
        bid=Decimal("100"),
        ask=Decimal("101"),
        trade_at=NOW,
        last_trade=Decimal("100"),
        events_valid_until=NOW + timedelta(minutes=1),
        session_close_at=NOW + timedelta(hours=1),
        complete_close_at=NOW - timedelta(minutes=1),
        complete_close=Decimal("101"),
        complete_history_verified=True,
    )


@pytest.mark.parametrize("age", [5, 8, 24, 120, None])
@pytest.mark.parametrize("action", list(ExitEvidenceAction))
def test_trade_age_only_gates_trade_derived_actions(age, action):
    item = replace(
        evidence(action),
        trade_at=None if age is None else NOW - timedelta(seconds=age),
        last_trade=None if age is None else Decimal("100"),
    )
    expected = (
        ("ACTION_TRADE_EVIDENCE_STALE",)
        if (action is ExitEvidenceAction.TRADE_TARGET and age != 5)
        else ()
    )
    assert item.validation_codes(NOW) == expected


@pytest.mark.parametrize("source", ["quote_at", "broker_observed_at"])
@pytest.mark.parametrize("age", [-1, 5, 6])
def test_original_clock_boundary(source, age):
    item = replace(evidence(), **{source: NOW - timedelta(seconds=age)})
    assert bool(item.validation_codes(NOW)) is (age != 5)


@pytest.mark.parametrize("version", [True, False, 0, 2, "1"])
def test_version_not_coerced(version):
    assert replace(evidence(), version=version).validation_codes(NOW) == (
        "ACTION_EVIDENCE_INVALID",
    )


def test_command_identity_and_runner_bid_are_bound():
    item = evidence(ExitEvidenceAction.RUNNER_STOP)
    args = dict(plan_decision_hash="a" * 64, symbol="TEST", now=NOW)
    assert item.command_codes("RAISE_RUNNER_STOP", proposed_stop=Decimal("99"), **args) == ()
    assert "RUNNER_STOP_NOT_BELOW_EXECUTABLE_BID" in item.command_codes(
        "RAISE_RUNNER_STOP",
        proposed_stop=Decimal("100"),
        **args,
    )
    assert "ACTION_EVIDENCE_IDENTITY_MISMATCH" in item.command_codes(
        "RAISE_RUNNER_STOP",
        proposed_stop=Decimal("99"),
        **dict(args, symbol="OTHER"),
    )
    assert "ACTION_EVIDENCE_COMMAND_MISMATCH" in item.command_codes("FIRST_REDUCTION", **args)
    assert replace(item, complete_history_verified=False).validation_codes(NOW) == (
        "ACTION_COMPLETE_BAR_INVALID",
    )
