"""Owner research is explicit Paper authority, never a forged qualification."""

from __future__ import annotations

import json
import os
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker
from test_champion_v1 import _bar

from swing_trading_assistant.persistence.champion import _verify_promoted_release
from swing_trading_assistant.strategy import promotion
from swing_trading_assistant.strategy.activation import (
    PaperStrategyFrozen,
    PostgresPaperStrategyAuthority,
)
from swing_trading_assistant.strategy.champion_v1 import Regime, evaluate
from swing_trading_assistant.strategy.promotion import (
    RESEARCH_PARAMETERS,
    RESEARCH_VERSION,
    PostgresPaperStrategyGovernor,
    RuntimeAssessment,
)
from swing_trading_assistant.strategy.release import BASELINE_RELEASE

NOW = datetime(2055, 1, 4, 16, tzinfo=UTC)
REQUEST = {
    "approval_reference": "owner-2026-09-08-shallow-pullback",
    "expected_base_version": BASELINE_RELEASE.version,
    "expected_base_parameter_hash": BASELINE_RELEASE.parameter_hash,
}


def test_research_changes_only_shallow_pullback_not_safety_or_baseline() -> None:
    assert RESEARCH_PARAMETERS.changed_fields(BASELINE_RELEASE.parameters) == (
        "pullback_depth_min",
    )
    assert BASELINE_RELEASE.parameters.pullback_depth_min == Decimal("0.03")
    bars = [
        _bar(
            i,
            str(100 + i / 2 - 0.4),
            str(100 + i / 2 + 0.8),
            str(100 + i / 2 - 0.8),
            str(100 + i / 2),
        )
        for i in range(214)
    ]
    bars.extend(
        [
            _bar(214, "207", "220", "206", "216"),
            _bar(215, "216", "219", "215", "217"),
            _bar(216, "216", "218", "214.5", "215"),
            _bar(217, "216", "218.5", "215", "218"),
        ]
    )
    assert evaluate(bars, Regime.GREEN).rejection_reasons == ("PULLBACK_DEPTH_OUT_OF_RANGE",)
    assert evaluate(bars, Regime.GREEN, parameters=RESEARCH_PARAMETERS).candidate is not None
    assert (
        "REGIME_INELIGIBLE"
        in evaluate(
            bars,
            Regime.RED,
            parameters=RESEARCH_PARAMETERS,
        ).rejection_reasons
    )


@pytest.mark.parametrize(
    "change",
    [
        {"approval_reference": ""},
        {"approval_reference": "unbounded\ntext"},
        {"expected_base_version": "changed"},
        {"expected_base_parameter_hash": "0" * 64},
    ],
)
def test_research_rejects_invalid_request_without_database_access(change: dict[str, str]) -> None:
    factory = MagicMock()
    with pytest.raises(ValueError):
        PostgresPaperStrategyGovernor(factory).activate_owner_research(
            now=NOW,
            **{**REQUEST, **change},  # type: ignore[arg-type]
        )
    factory.begin.assert_not_called()


def _seed_baseline(session: Session) -> uuid.UUID:
    base_id = uuid.uuid4()
    session.execute(
        text(
            "INSERT INTO strategy_versions "
            "(id,strategy_id,version,parameter_hash,code_hash,status,activated_at) "
            "VALUES (:id,:strategy,:version,:hash,:code,'ACTIVE',:now)"
        ),
        {
            "id": base_id,
            "strategy": BASELINE_RELEASE.strategy_id,
            "version": BASELINE_RELEASE.version,
            "hash": BASELINE_RELEASE.parameter_hash,
            "code": BASELINE_RELEASE.code_hash,
            "now": NOW,
        },
    )
    session.execute(
        text(
            "INSERT INTO strategy_parameter_sets "
            "(id,strategy_version_id,source_hypothesis_id,schema_version,family,"
            "parameter_hash,parameters,created_at) VALUES (:id,:base,NULL,"
            "'trend-pullback-parameters-v1','trend_pullback_v1',:hash,CAST(:params AS jsonb),:now)"
        ),
        {
            "id": uuid.uuid4(),
            "base": base_id,
            "hash": BASELINE_RELEASE.parameter_hash,
            "params": json.dumps(BASELINE_RELEASE.parameters.as_json_value()),
            "now": NOW,
        },
    )
    promotion._append_activation(
        session,
        strategy_version_id=base_id,
        prior_strategy_version_id=None,
        trial_id=None,
        action="BASELINE",
        reason_codes=("TEST_BASELINE",),
        paper_authority=True,
        now=NOW - timedelta(minutes=1),
        identity_suffix=str(base_id),
    )
    return base_id


def _seed_checkpoint(
    session: Session, observed_at: datetime, *, claim_hashes: dict[str, str] | None = None,
) -> None:
    portfolio_id = session.execute(
        text("SELECT id FROM portfolios WHERE portfolio_key='CHAMPION_PAPER'")
    ).scalar_one()
    account_id, snapshot_id, checkpoint_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    common = {"portfolio": portfolio_id, "now": observed_at, "hash": uuid.uuid4().hex * 2}
    session.execute(
        text(
            "INSERT INTO paper_account_observations "
            "(id,portfolio_id,broker,is_complete,cash,equity,"
            "non_marginable_buying_power,trading_blocked,account_blocked,trade_suspended_by_user,"
            "broker_observed_at,ingested_at,content_hash) VALUES (:id,:portfolio,'ALPACA_PAPER',"
            "true,100000,100000,100000,false,false,false,:now,:now,:hash)"
        ),
        {**common, "id": account_id},
    )
    session.execute(
        text(
            "INSERT INTO paper_position_snapshots (id,portfolio_id,broker,is_complete,"
            "broker_observed_at,ingested_at,content_hash,raw_snapshot) "
            "VALUES (:id,:portfolio,'ALPACA_PAPER',true,:now,:now,:hash,'{}'::jsonb)"
        ),
        {**common, "id": snapshot_id},
    )
    session.execute(
        text(
            "INSERT INTO paper_broker_checkpoints "
            "(id,portfolio_id,account_observation_id,position_snapshot_id,broker,account_status,"
            "currency,required_notional,status,expected_positions,actual_positions,"
            "open_order_client_ids,open_orders_complete,recent_order_client_ids,recent_orders_complete,"
            "discrepancy_codes,checkpoint_hash,idempotency_key,broker_observed_at,recorded_at,"
            "known_terminal_recent_order_client_ids,known_terminal_recent_orders_complete,"
            "known_terminal_recent_orders_snapshot_hash,known_terminal_recent_orders_observed_after,"
            "known_terminal_recent_orders_observed_through,recent_order_semantic_snapshot,"
            "recent_order_semantic_snapshot_hash,known_open_order_semantic_snapshot,"
            "known_open_orders_complete,known_open_orders_snapshot_hash,"
            "portfolio_commitment_snapshot_hash) "
            "VALUES (:id,:portfolio,:account,:snapshot,'ALPACA_PAPER','ACTIVE','USD',"
            ":notional,'CLEAR',"
            "'{}'::jsonb,'{}'::jsonb,'[]'::jsonb,true,'[]'::jsonb,true,'[]'::jsonb,:hash,:key,:now,:now,"
            "'[]'::jsonb,true,:known,:after,:now,'[]'::jsonb,:semantic,'[]'::jsonb,true,:opened,"
            ":commitment)"
        ),
        {
            **common,
            "id": checkpoint_id,
            "account": account_id,
            "snapshot": snapshot_id,
            "after": observed_at - timedelta(days=1),
            "key": f"research-test:{checkpoint_id}",
            "notional": 100000 if claim_hashes is not None else 0,
            **dict.fromkeys(("known", "semantic", "opened", "commitment"), common["hash"]),
            **(claim_hashes or {}),
        },
    )


def _seed_unsubmitted_plan(session: Session, base_id: uuid.UUID) -> uuid.UUID:
    instrument_id, signal_id, plan_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    session.execute(
        text(
            "INSERT INTO instruments (id,symbol,asset_type,exchange,created_at) "
            "VALUES (:id,'RESEARCHTEST','EQUITY','NASDAQ',:now)"
        ),
        {"id": instrument_id, "now": NOW},
    )
    session.execute(
        text(
            "INSERT INTO signals (id,instrument_id,strategy_version_id,signal_session,"
            "pivot_session,decision_snapshot,created_at) "
            "VALUES (:id,:instrument,:base,:day,:day,'{}'::jsonb,:now)"
        ),
        {
            "id": signal_id,
            "instrument": instrument_id,
            "base": base_id,
            "day": NOW.date(),
            "now": NOW,
        },
    )
    session.execute(
        text(
            "INSERT INTO trade_plans (id,signal_id,portfolio,state,entry_trigger,maximum_entry,"
            "initial_stop,quantity,valid_from,expires_at,published_at) "
            "VALUES (:id,:signal,'CHAMPION_PAPER','PUBLISHED_NO_SUBMISSION',"
            "100,101,95,1,:now,:end,:now)"
        ),
        {"id": plan_id, "signal": signal_id, "now": NOW, "end": NOW + timedelta(days=1)},
    )
    return plan_id


@pytest.mark.skipif(os.environ.get("RUN_POSTGRES_INTEGRATION") != "1", reason="requires PostgreSQL")
def test_research_pg_preflight_activation_retry_planning_freeze_and_rollback(monkeypatch) -> None:
    engine = create_engine(os.environ["DATABASE_URL"])
    try:
        with engine.connect() as connection, connection.begin() as outer:
            factory = sessionmaker(bind=connection, join_transaction_mode="create_savepoint")
            with factory.begin() as session:
                base_id = _seed_baseline(session)
                plan_id = _seed_unsubmitted_plan(session, base_id)
            governor = PostgresPaperStrategyGovernor(factory)
            blocked = governor.activate_owner_research(now=NOW, execute=True, **REQUEST)
            assert blocked.status == "DEFERRED"
            assert "PAPER_STRATEGY_SWITCH_REQUIRES_FRESH_CLEAR_CHECKPOINT" in blocked.reason_codes
            with factory.begin() as session:
                _seed_checkpoint(session, NOW)
            stale = governor.activate_owner_research(
                now=NOW + timedelta(minutes=11),
                execute=True,
                **REQUEST,
            )
            assert stale.status == "DEFERRED"
            count = connection.execute(text("SELECT count(*) FROM strategy_versions")).scalar_one()
            assert governor.activate_owner_research(now=NOW, **REQUEST).status == "READY"
            assert (
                connection.execute(text("SELECT count(*) FROM strategy_versions")).scalar_one()
                == count
            )
            result = governor.activate_owner_research(now=NOW, execute=True, **REQUEST)
            assert result.status == "COMPLETE"
            assert result.action == "EXPERIMENTAL"
            assert result.strategy_version == RESEARCH_VERSION
            assert (
                connection.execute(
                    text("SELECT state FROM trade_plans WHERE id=:id"), {"id": plan_id}
                ).scalar_one()
                == "CANCELED"
            )
            assert (
                connection.execute(
                    text(
                        "SELECT count(*) FROM audit_events WHERE entity_id=:id AND "
                        "action='PAPER_TRADE_PLAN_CANCELED_FOR_RESEARCH_ACTIVATION'"
                    ),
                    {"id": plan_id},
                ).scalar_one()
                == 1
            )
            active = PostgresPaperStrategyAuthority(factory).active_release()
            assert active.parameters == RESEARCH_PARAMETERS
            with factory() as session:
                authority = promotion._latest_activation(session)
                assert authority is not None
                assert authority["trial_id"] is None
                assert authority["trial_hash"] is None
                assert authority["prior_strategy_version_id"] == base_id
                assert not authority["live_authority"]
                _verify_promoted_release(session, active, authority["strategy_version_id"])
            retry = governor.activate_owner_research(
                now=NOW + timedelta(seconds=1), execute=True, **REQUEST
            )
            assert retry.status == "IDLE"
            provenance = connection.execute(
                text(
                    "SELECT event_data FROM audit_events "
                    "WHERE action='OWNER_PAPER_RESEARCH_AUTHORIZED'"
                )
            ).scalar_one()
            assert provenance["approval_reference"] == REQUEST["approval_reference"]
            assert provenance["qualification"] == "UNPROVEN_OWNER_AUTHORIZED_RESEARCH"
            assessed = governor.reconcile(now=NOW + timedelta(seconds=2))
            assert assessed.assessment_status == "INSUFFICIENT"
            # Force only the risk verdict; the real immutable freeze path runs.
            monkeypatch.setattr(
                promotion,
                "_assess_promoted_release",
                lambda *args, **kwargs: RuntimeAssessment(
                    "DEGRADED", ("TEST_LOSS_LIMIT",), NOW, "d" * 64, {}
                ),
            )
            frozen = governor.reconcile(now=NOW + timedelta(seconds=3))
            assert frozen.action == "FROZEN"
            # W-27: held FROZEN for the owner, never rolled back automatically.
            held = governor.reconcile(now=NOW + timedelta(seconds=4))
            assert (held.status, held.action, held.reason_codes) == (
                "DEFERRED", "FROZEN", (promotion.FROZEN_AWAITING_OWNER_REACTIVATION,))
            with pytest.raises(PaperStrategyFrozen):
                PostgresPaperStrategyAuthority(factory).active_release()
            with pytest.raises(RuntimeError, match="authority changed"):
                governor.activate_owner_research(
                    now=NOW + timedelta(seconds=5), execute=True, **REQUEST
                )
            outer.rollback()
    finally:
        engine.dispose()


def test_research_waits_for_portfolio_lock_before_reading_safety(monkeypatch) -> None:
    factory = MagicMock()
    session = factory.begin.return_value.__enter__.return_value
    session.execute.return_value.scalar_one.return_value = False
    active = {
        "version": BASELINE_RELEASE.version,
        "parameter_hash": BASELINE_RELEASE.parameter_hash,
        "action": "BASELINE",
    }
    monkeypatch.setattr(promotion, "_latest_activation", lambda _: active)
    monkeypatch.setattr(promotion, "_validate_active_identity", lambda _: None)

    def safety(_session, *, now):
        sql = [str(call.args[0]) for call in session.execute.call_args_list]
        assert "paper-strategy-activation" in sql[0]
        assert "portfolio-entry-claim:CHAMPION_PAPER" in sql[1]
        return ("PAPER_STRATEGY_SWITCH_DEFERRED_OPEN_POSITIONS",)

    monkeypatch.setattr(promotion, "_switch_safety_reasons", safety)
    activate = MagicMock()
    monkeypatch.setattr(promotion, "_activate_parameters", activate)
    result = PostgresPaperStrategyGovernor(factory).activate_owner_research(
        now=NOW,
        execute=True,
        **REQUEST,
    )
    assert result.status == "DEFERRED"
    activate.assert_not_called()


@pytest.mark.skipif(os.environ.get("RUN_POSTGRES_INTEGRATION") != "1", reason="requires PostgreSQL")
def test_research_cannot_read_authority_during_concurrent_portfolio_claim(monkeypatch) -> None:
    engine = create_engine(
        os.environ["DATABASE_URL"], connect_args={"options": "-c lock_timeout=250ms"}
    )
    read = MagicMock()
    monkeypatch.setattr(promotion, "_latest_activation", read)
    try:
        with engine.begin() as claiming:
            claiming.execute(
                text(
                    "SELECT pg_advisory_xact_lock("
                    "hashtextextended('portfolio-entry-claim:CHAMPION_PAPER', 0))"
                )
            )
            with pytest.raises(DBAPIError):
                PostgresPaperStrategyGovernor(sessionmaker(bind=engine)).activate_owner_research(
                    now=NOW,
                    execute=True,
                    **REQUEST,
                )
            read.assert_not_called()
    finally:
        engine.dispose()
