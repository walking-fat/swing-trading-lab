"""T6: each plan is validated against the authority active when it was published."""

import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text

from swing_trading_assistant.paper_worker_runtime import (
    PLAN_CONTRACT_AUTHORITY_JOINS,
    plan_contract_authority_is_valid,
)

SHALLOW, HOLD = uuid4(), uuid4()
# Production shape at 2026-09-28: shallow EXPERIMENTAL 09-08, conditional hold
# EXPERIMENTAL 09-28 01:04; 11 ACTIVE shallow plans published 09-15..09-24.
SHALLOW_AT = datetime(2026, 9, 8, 17, 27, 44, tzinfo=UTC)
HOLD_AT = datetime(2026, 9, 28, 1, 4, 38, tzinfo=UTC)
LEGACY_PUBLISHED = tuple(
    datetime(2026, 9, 15, 23, 22, tzinfo=UTC) + timedelta(hours=21 * i) for i in range(11)
)


def _row(**changes):
    row = dict(
        strategy_version_id=SHALLOW,
        published_at=LEGACY_PUBLISHED[0],
        authority_action="EXPERIMENTAL",
        authority_strategy_version_id=SHALLOW,
        authority_occurred_at=SHALLOW_AT,
        paper_authority=True,
        live_authority=False,
        current_authority_action="EXPERIMENTAL",
        current_paper_authority=True,
        current_live_authority=False,
    )
    row.update(changes)
    return row


def test_eleven_legacy_plans_keep_their_publish_time_contract():
    assert LEGACY_PUBLISHED[-1] < HOLD_AT
    for published in LEGACY_PUBLISHED:
        assert plan_contract_authority_is_valid(_row(published_at=published))


def test_new_plan_uses_current_authority_and_old_contract_cannot_be_borrowed():
    new = _row(strategy_version_id=HOLD, published_at=HOLD_AT + timedelta(minutes=1),
               authority_strategy_version_id=HOLD, authority_occurred_at=HOLD_AT)
    assert plan_contract_authority_is_valid(new)
    # A shallow plan published after the switch has no shallow authority.
    assert not plan_contract_authority_is_valid(
        _row(published_at=HOLD_AT + timedelta(minutes=1), authority_strategy_version_id=HOLD,
             authority_occurred_at=HOLD_AT)
    )


@pytest.mark.parametrize("action", ["PROMOTED", "ROLLED_BACK", "EXPERIMENTAL"])
def test_later_activation_never_invalidates_existing_plan(action):
    assert plan_contract_authority_is_valid(_row(current_authority_action=action))


@pytest.mark.parametrize(
    "changes",
    [
        dict(current_authority_action="FROZEN", current_paper_authority=False),
        dict(current_paper_authority=False),
        dict(current_live_authority=True),
        dict(live_authority=True),
        dict(paper_authority=False),
        dict(authority_action="FROZEN"),
        dict(authority_strategy_version_id=None),
        dict(authority_strategy_version_id=HOLD),
        dict(authority_occurred_at=LEGACY_PUBLISHED[0] + timedelta(seconds=1)),
        dict(published_at=None),
        dict(published_at=LEGACY_PUBLISHED[0].replace(tzinfo=None)),
    ],
)
def test_contract_fails_closed(changes):
    assert not plan_contract_authority_is_valid(_row(**changes))


@pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1", reason="requires isolated PostgreSQL"
)
def test_postgres_joins_bind_prod_shape_to_publish_time_authority():
    engine = create_engine(os.environ["DATABASE_URL"])
    assert engine.url.database.startswith("swing_ui_positions_")
    try:
        with engine.connect() as connection, connection.begin() as outer:
            connection.execute(text(
                "CREATE TEMP TABLE paper_strategy_activation_events ("
                "id uuid, action text, strategy_version_id uuid, paper_authority boolean, "
                "live_authority boolean, occurred_at timestamptz) ON COMMIT DROP"
            ))
            connection.execute(text(
                "CREATE TEMP TABLE plan (id int, published_at timestamptz, "
                "strategy_version_id uuid) ON COMMIT DROP"
            ))
            baseline = uuid4()
            for version, at, action in (
                (baseline, datetime(2026, 9, 4, 17, 2, tzinfo=UTC), "BASELINE"),
                (SHALLOW, SHALLOW_AT, "EXPERIMENTAL"),
                (HOLD, HOLD_AT, "EXPERIMENTAL"),
            ):
                connection.execute(text(
                    "INSERT INTO paper_strategy_activation_events VALUES "
                    "(:id,:action,:version,true,false,:at)"
                ), {"id": uuid4(), "action": action, "version": version, "at": at})
            plans = [(i, at, SHALLOW) for i, at in enumerate(LEGACY_PUBLISHED)]
            plans.append((99, HOLD_AT + timedelta(seconds=65), HOLD))
            for plan_id, at, version in plans:
                connection.execute(text("INSERT INTO plan VALUES (:id,:at,:v)"),
                                   {"id": plan_id, "at": at, "v": version})
            query = (
                "SELECT plan.id, plan.published_at, plan.strategy_version_id, "
                "authority.action AS authority_action, "
                "authority.strategy_version_id AS authority_strategy_version_id, "
                "authority.paper_authority, authority.live_authority, "
                "authority.occurred_at AS authority_occurred_at, "
                "current_authority.action AS current_authority_action, "
                "current_authority.paper_authority AS current_paper_authority, "
                "current_authority.live_authority AS current_live_authority "
                "FROM plan " + PLAN_CONTRACT_AUTHORITY_JOINS + " ORDER BY plan.id"
            )
            rows = connection.execute(text(query)).mappings().all()
            assert len(rows) == 12
            assert all(plan_contract_authority_is_valid(dict(r)) for r in rows)
            assert [r["authority_strategy_version_id"] for r in rows[:11]] == [SHALLOW] * 11
            # A later rollback leaves every existing plan valid; FROZEN stops entries.
            connection.execute(text(
                "INSERT INTO paper_strategy_activation_events VALUES "
                "(:id,'ROLLED_BACK',:v,true,false,:at)"
            ), {"id": uuid4(), "v": SHALLOW, "at": HOLD_AT + timedelta(days=1)})
            rows = connection.execute(text(query)).mappings().all()
            assert all(plan_contract_authority_is_valid(dict(r)) for r in rows)
            connection.execute(text(
                "INSERT INTO paper_strategy_activation_events VALUES "
                "(:id,'FROZEN',:v,false,false,:at)"
            ), {"id": uuid4(), "v": SHALLOW, "at": HOLD_AT + timedelta(days=2)})
            rows = connection.execute(text(query)).mappings().all()
            assert not any(plan_contract_authority_is_valid(dict(r)) for r in rows)
            outer.rollback()
    finally:
        engine.dispose()
