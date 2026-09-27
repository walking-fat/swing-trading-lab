"""Conditional extension evidence is hashed, contiguous and cutoff-bound."""

import uuid
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from unittest.mock import Mock

import pytest
from test_shadow_challenger import NOW, _observation, _shadow_plan

from swing_trading_assistant.strategy.shadow_challenger import (
    ShadowLifecycle,
    apply_shadow_observation,
)
from swing_trading_assistant.strategy.shadow_repository import _conditional_close_evidence


def _close_payload():
    at = NOW - timedelta(days=1)
    return dict(
        completed_closes=tuple(Decimal(i) for i in range(101, 107)),
        completed_closes_at=at,
        completed_closes_expected_at=at,
        completed_close_source_hashes=tuple(str(i) * 64 for i in range(1, 7)),
        completed_close_source_times=(at,) * 6,
    )


def test_optional_close_evidence_changes_hash_and_binds_source_identity():
    old = _observation(sequence=1, received_at=NOW, last="107", bid="106.9", ask="107.1")
    assert old.completed_close_evidence == {}
    new = replace(old, **_close_payload())
    assert new.observation_hash != old.observation_hash
    revised = replace(new, completed_close_source_hashes=("a" * 64,) * 6)
    assert revised.observation_hash != new.observation_hash
    assert (
        replace(
            new,
            **dict.fromkeys(("completed_closes_at", "completed_closes_expected_at")),
            completed_closes=(),
            completed_close_source_hashes=(),
            completed_close_source_times=(),
        ).observation_hash
        == old.observation_hash
    )


@pytest.mark.parametrize(
    "change",
    [
        {"completed_closes": (Decimal("106"),) * 5},
        {"completed_closes": (Decimal("NaN"),) * 6},
        {"completed_closes_at": NOW - timedelta(days=2)},
        {"completed_close_source_times": (NOW + timedelta(days=1),) * 6},
        {"completed_closes_expected_at": NOW + timedelta(days=1)},
    ],
)
def test_rejects_incomplete_or_lookahead_close_evidence(change):
    old = _observation(sequence=1, received_at=NOW, last="107", bid="106.9", ask="107.1")
    with pytest.raises(ValueError):
        replace(old, **(_close_payload() | change))


def _query(rows):
    session = Mock()
    session.execute.return_value.mappings.return_value.all.return_value = rows
    result = _conditional_close_evidence(
        session,
        plan_id=uuid.uuid4(),
        market_session=NOW.date(),
        evidence_cutoff_at=NOW,
    )
    return result, str(session.execute.call_args.args[0])


def _rows():
    return [
        dict(
            session_date=(NOW - timedelta(days=6 - i)).date(),
            close_at=NOW - timedelta(days=6 - i),
            close=Decimal(101 + i),
            ingested_at=NOW - timedelta(days=6 - i),
            raw_content_hash=str(i + 1) * 64,
        )
        for i in range(6)
    ]


def test_repository_requires_exact_calendar_coverage_and_known_revisions():
    result, sql = _query(_rows())
    assert result["completed_closes"] == tuple(Decimal(i) for i in range(101, 107))
    assert result["completed_closes_at"] == NOW - timedelta(days=1)
    assert "LEFT JOIN canonical" in sql
    assert "session_date < :market_session" in sql
    assert "ingested_at <= :evidence_cutoff_at" in sql
    rows = _rows()
    rows[2]["close"] = None
    missing, _ = _query(rows)
    assert missing == {"completed_closes_expected_at": NOW - timedelta(days=1)}
    short, _ = _query(_rows()[1:])
    assert "completed_closes" not in short
    assert _query([])[0] == {}


def test_shadow_forwards_frozen_closes_to_shared_exit_state_machine(monkeypatch):
    import swing_trading_assistant.strategy.shadow_challenger as module

    plan = _shadow_plan()
    trigger = _observation(sequence=1, received_at=NOW, last="100.5", bid="100.4", ask="100.6")
    pending = apply_shadow_observation(
        plan=plan,
        lifecycle=ShadowLifecycle(),
        observation=trigger,
        holding_session=0,
    )
    fill = _observation(
        sequence=2,
        received_at=NOW + timedelta(seconds=30),
        last="101",
        bid="100.9",
        ask="101.1",
        previous=pending.last_observation_hash,
        interval_start=pending.last_evidence_cutoff_at,
        interval_low="100",
        interval_min_ask="101",
    )
    opened = apply_shadow_observation(
        plan=plan,
        lifecycle=pending,
        observation=fill,
        holding_session=0,
    )
    observed = replace(
        _observation(
            sequence=3,
            received_at=NOW + timedelta(seconds=60),
            last="107",
            bid="106.9",
            ask="107.1",
            previous=opened.last_observation_hash,
            interval_start=opened.last_evidence_cutoff_at,
            interval_low="106",
            interval_min_ask="106.5",
        ),
        **_close_payload(),
    )
    real_apply = module.apply_exit_observation
    captured = []

    def capture(exit_state, paper_plan, observation):
        captured.append(observation)
        return real_apply(exit_state, paper_plan, observation)

    monkeypatch.setattr(module, "apply_exit_observation", capture)
    apply_shadow_observation(
        plan=plan,
        lifecycle=opened,
        observation=observed,
        holding_session=11,
        event_snapshot_current=True,
    )
    assert captured[0].completed_closes == observed.completed_closes
    assert captured[0].completed_closes_at == observed.completed_closes_at
    assert captured[0].completed_closes_expected_at == observed.completed_closes_expected_at


def test_hold_audit_roundtrip_keeps_legacy_omission_and_reproduces_new_evidence():
    from swing_trading_assistant.execution.paper_exit import HoldEvaluation, new_paper_exit
    from swing_trading_assistant.strategy.shadow_repository import (
        _lifecycle_from_value,
        _lifecycle_value,
    )

    legacy = ShadowLifecycle(exit_state=new_paper_exit(_shadow_plan().paper_plan))
    legacy_value = _lifecycle_value(legacy)
    assert "hold_evaluation" not in legacy_value["exit_state"]
    assert _lifecycle_value(_lifecycle_from_value(legacy_value)) == legacy_value
    audit = HoldEvaluation(
        policy="conditional-hold-v1",
        holding_day=11,
        observed_at=NOW,
        closes=tuple(Decimal(i) for i in range(101, 107)),
        complete_at=NOW - timedelta(days=1),
        expected_complete_at=NOW - timedelta(days=1),
        actual_entry=Decimal(100),
        initial_risk=Decimal(5),
        time_exit_due=False,
        session_close_at=NOW.replace(hour=20),
    )
    current = replace(legacy, exit_state=replace(legacy.exit_state, hold_evaluation=audit))
    value = _lifecycle_value(current)
    rebuilt = _lifecycle_from_value(value)
    assert rebuilt.exit_state.hold_evaluation == audit
    assert _lifecycle_value(rebuilt) == value
