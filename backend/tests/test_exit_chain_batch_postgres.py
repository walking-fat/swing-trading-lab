"""Real PostgreSQL parity for batched member ordering and plan isolation."""

import os
from uuid import UUID

import pytest
from sqlalchemy import create_engine, text

from swing_trading_assistant.persistence.paper_exit import (
    EXIT_CHAIN_ACTION_HASHES_SQL,
    EXIT_CHAIN_COMMAND_HASHES_SQL,
    EXIT_EVENT_ACTION_HASHES_SQL,
    EXIT_EVENT_COMMAND_HASHES_SQL,
)


@pytest.mark.skipif(os.environ.get("RUN_POSTGRES_INTEGRATION") != "1", reason="requires PostgreSQL")
def test_batched_members_match_individual_queries_with_empty_events_and_other_plan():
    engine = create_engine(os.environ["DATABASE_URL"])
    assert engine.url.database.startswith("swing_ui_positions_")
    try:
        with engine.connect() as connection, connection.begin():
            # Temporary relations exercise the unchanged query column types without
            # weakening immutable production triggers or persisting fixture rows.
            connection.execute(text("CREATE TEMP TABLE paper_exit_events "
                                    "(id uuid, trade_plan_id uuid, event_version integer) "
                                    "ON COMMIT DROP"))
            connection.execute(text("CREATE TEMP TABLE paper_exit_commands "
                                    "(id uuid, exit_event_id uuid, command_hash text) "
                                    "ON COMMIT DROP"))
            connection.execute(text("CREATE TEMP TABLE paper_exit_actions "
                                    "(exit_command_id uuid, action_sequence integer, "
                                    "action_hash text) ON COMMIT DROP"))
            for number in range(1, 102):
                connection.execute(
                    text("INSERT INTO paper_exit_events VALUES (:id,:plan,:version)"),
                    {"id": UUID(int=number), "plan": UUID(int=1 if number < 101 else 2),
                     "version": number},
                )
                if number % 2 == 0 or number == 101:
                    for offset in (2, 1):
                        command = UUID(int=number * 10 + offset)
                        connection.execute(text("INSERT INTO paper_exit_commands VALUES "
                                                "(:id,:event,:hash)"),
                                           {"id": command, "event": UUID(int=number),
                                            "hash": str(command)})
                        for sequence in (2, 1):
                            connection.execute(text("INSERT INTO paper_exit_actions VALUES "
                                                    "(:id,:sequence,:hash)"),
                                               {"id": command, "sequence": sequence,
                                                "hash": f"{command}:{sequence}"})
            for batched, individual, column in (
                (EXIT_CHAIN_COMMAND_HASHES_SQL, EXIT_EVENT_COMMAND_HASHES_SQL, "command_hash"),
                (EXIT_CHAIN_ACTION_HASHES_SQL, EXIT_EVENT_ACTION_HASHES_SQL, "action_hash"),
            ):
                actual = connection.execute(text(batched), {"trade_plan_id": UUID(int=1)}).all()
                expected = []
                for number in range(1, 101):
                    identity = UUID(int=number)
                    values = connection.execute(text(individual), {"exit_event_id": identity})
                    expected.extend((identity, row._mapping[column]) for row in values)
                assert actual == expected
    finally:
        engine.dispose()
