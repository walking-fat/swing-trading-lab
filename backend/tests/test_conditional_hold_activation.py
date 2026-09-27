"""Capability deployment cannot implicitly switch the strategy or old holdings."""

import os
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pytest

from swing_trading_assistant.strategy import promotion
from swing_trading_assistant.strategy.conditional_hold_activation import (
    activate_conditional_hold_research,
)

NOW = datetime(2026, 9, 27, tzinfo=UTC)
REQUEST = dict(
    now=NOW,
    approval_reference="owner-conditional-hold-v1:test",
    expected_base_version=promotion.RESEARCH_VERSION,
    expected_base_parameter_hash=promotion.RESEARCH_PARAMETERS.parameter_hash,
)


def setup_governor(monkeypatch, reasons=()):
    factory = MagicMock()
    session = factory.begin.return_value.__enter__.return_value
    session.execute.return_value.scalar_one.return_value = False
    monkeypatch.setattr(
        promotion,
        "_latest_activation",
        lambda s: {
            "version": promotion.RESEARCH_VERSION,
            "parameter_hash": promotion.RESEARCH_PARAMETERS.parameter_hash,
            "action": "EXPERIMENTAL",
        },
    )
    monkeypatch.setattr(promotion, "_validate_active_identity", lambda a: None)

    def safety(s, *, now):
        keys = [c.args[1]["key"] for c in s.execute.call_args_list[:2]]
        assert keys == ["paper-strategy-activation", "portfolio-entry-claim:CHAMPION_PAPER"]
        return reasons

    monkeypatch.setattr(promotion, "_switch_safety_reasons", safety)
    activate = MagicMock(
        return_value=(
            promotion.StrategyActivationCycleResult("COMPLETE", (), action="EXPERIMENTAL"),
            "activation-id",
        )
    )
    monkeypatch.setattr(promotion, "_activate_parameters", activate)
    return factory, session, activate


def test_preflight_never_writes_even_waiting(monkeypatch):
    for reasons in [(), ("PAPER_STRATEGY_SWITCH_DEFERRED_OPEN_POSITIONS",)]:
        factory, session, activate = setup_governor(monkeypatch, reasons)
        result = activate_conditional_hold_research(factory, **REQUEST)
        assert result.status == ("WAITING_SAFE_WINDOW" if reasons else "READY")
        activate.assert_not_called()
        assert not any("INSERT" in str(c.args[0]) for c in session.execute.call_args_list)


def test_waiting_is_durable_no_authority_or_position_mutation(monkeypatch):
    reasons = ("PAPER_STRATEGY_SWITCH_DEFERRED_OPEN_POSITIONS",)
    factory, session, activate = setup_governor(monkeypatch, reasons)
    assert activate_conditional_hold_research(factory, execute=True, **REQUEST).status == (
        "WAITING_SAFE_WINDOW"
    )
    activate.assert_not_called()
    calls = [c for c in session.execute.call_args_list if "INSERT" in str(c.args[0])]
    assert len(calls) == 1 and "INSERT INTO audit_events" in str(calls[0].args[0])
    data = calls[0].args[1]
    assert data["action"] == "CONDITIONAL_HOLD_WAITING_SAFE_WINDOW"
    assert '"paper_authority":false' in data["event_data"]
    assert '"automatic_retry":false' in data["event_data"]
    assert "ON CONFLICT (idempotency_key) DO NOTHING" in str(calls[0].args[0])


def test_safe_explicit_activation_changes_only_exit_policy(monkeypatch):
    factory, _, activate = setup_governor(monkeypatch)
    assert activate_conditional_hold_research(factory, execute=True, **REQUEST).status == "COMPLETE"
    assert activate.call_args.kwargs["parameters"].changed_fields(
        promotion.RESEARCH_PARAMETERS
    ) == ("exit_policy",)
    assert activate.call_args.kwargs["activation_action"] == "EXPERIMENTAL"


@pytest.mark.parametrize(
    "reference",
    ["owner-old-approval", "owner-conditional-hold-v1:", "owner-conditional-hold-v1:a\nb"],
)
def test_old_or_invalid_approval_cannot_activate(reference):
    factory = MagicMock()
    with pytest.raises(ValueError):
        activate_conditional_hold_research(factory, **{**REQUEST, "approval_reference": reference})
    factory.begin.assert_not_called()


def test_changed_authority_fails_before_safety_or_mutation(monkeypatch):
    factory, session, activate = setup_governor(monkeypatch)
    monkeypatch.setattr(
        promotion,
        "_latest_activation",
        lambda s: {"version": "changed", "parameter_hash": "0" * 64, "action": "EXPERIMENTAL"},
    )
    with pytest.raises(RuntimeError, match="changed"):
        activate_conditional_hold_research(factory, execute=True, **REQUEST)
    activate.assert_not_called()
    assert len(session.execute.call_args_list) == 2


def test_waiting_request_retries_share_durable_identity(monkeypatch):
    factory, session, _ = setup_governor(monkeypatch, ("OPEN_POSITIONS",))
    for _ in range(2):
        activate_conditional_hold_research(factory, execute=True, **REQUEST)
    writes = [
        c.args[1]
        for c in session.execute.call_args_list
        if "INSERT INTO audit_events" in str(c.args[0])
    ]
    assert len(writes) == 2
    assert writes[0]["idempotency_key"] == writes[1]["idempotency_key"]
    assert writes[0]["entity_id"] == writes[1]["entity_id"]


@pytest.mark.skipif(os.environ.get("RUN_POSTGRES_INTEGRATION") != "1", reason="requires PostgreSQL")
def test_pg_waiting_deduplicates_then_explicit_safe_retry_activates(monkeypatch):
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import sessionmaker
    from test_paper_research_activation import NOW as PG_NOW
    from test_paper_research_activation import REQUEST as SHALLOW_REQUEST
    from test_paper_research_activation import _seed_baseline, _seed_checkpoint

    request = {**REQUEST, "now": PG_NOW + timedelta(seconds=1)}
    engine = create_engine(os.environ["DATABASE_URL"])
    try:
        with engine.connect() as connection, connection.begin() as outer:
            factory = sessionmaker(bind=connection, join_transaction_mode="create_savepoint")
            with factory.begin() as session:
                _seed_baseline(session)
                _seed_checkpoint(session, PG_NOW)
            promotion.PostgresPaperStrategyGovernor(factory).activate_owner_research(
                now=PG_NOW, execute=True, **SHALLOW_REQUEST
            )
            original_safety = promotion._switch_safety_reasons
            monkeypatch.setattr(
                promotion, "_switch_safety_reasons", lambda s, *, now: ("OPEN_POSITIONS",)
            )
            for _ in range(2):
                result = activate_conditional_hold_research(factory, execute=True, **request)
                assert result.status == "WAITING_SAFE_WINDOW"
            assert (
                connection.execute(
                    text(
                        "SELECT count(*) FROM audit_events WHERE "
                        "action='CONDITIONAL_HOLD_WAITING_SAFE_WINDOW'"
                    )
                ).scalar_one()
                == 1
            )
            assert (
                connection.execute(
                    text(
                        "SELECT count(*) FROM strategy_versions WHERE "
                        "version='research-conditional-hold-v1'"
                    )
                ).scalar_one()
                == 0
            )
            monkeypatch.setattr(promotion, "_switch_safety_reasons", original_safety)
            assert activate_conditional_hold_research(factory, execute=True, **request).status == (
                "COMPLETE"
            )
            assert activate_conditional_hold_research(factory, execute=True, **request).status == (
                "IDLE"
            )
            assert (
                connection.execute(
                    text(
                        "SELECT count(*) FROM audit_events WHERE "
                        "action='CONDITIONAL_HOLD_RESEARCH_AUTHORIZED'"
                    )
                ).scalar_one()
                == 1
            )
            with pytest.raises(RuntimeError, match="different approval"):
                activate_conditional_hold_research(
                    factory,
                    execute=True,
                    **{**request, "approval_reference": "owner-conditional-hold-v1:other"},
                )
            outer.rollback()
    finally:
        engine.dispose()
