"""W-30: PLANS_SQL reads audit_events once, with results identical to the W-15 text.

The W-15 plan query found each plan's entry claim with a correlated subquery that
scanned ``audit_events`` once per plan (the claim row is keyed by the order intent,
so ``ix_audit_events_entity`` cannot find it by plan). The W-30 text pre-aggregates
the claim events in one pass. This test runs the old text (kept verbatim below) and
the new one on the same rows and compares every row and column, then checks with
EXPLAIN on the migrated schema that ``audit_events`` is no longer inside a SubPlan.

W-31: the same EXPLAIN check guards the ``closed_at`` subquery, which must probe the
0049 partial index ``ix_paper_exit_events_closed`` instead of reading every exit event
of the plan through ``ix_paper_exit_events_recovery``.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from datetime import UTC, date, datetime
from typing import Any

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Connection, make_url

from swing_trading_assistant import execution_evidence as ee

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1", reason="isolated PostgreSQL required"
)

AS_OF = datetime(2026, 11, 10, 21, tzinfo=UTC)
PARAMS = {"start_date": date(2026, 11, 1), "end_date": date(2026, 11, 9), "as_of": AS_OF}

# The W-15 PLANS_SQL before W-30, verbatim (correlated claim subquery).
OLD_PLANS_SQL = f"""
SELECT CAST(p.id AS text) AS plan_id, i.symbol, v.strategy_id,
       v.version AS strategy_version, s.signal_session,
       coalesce(p.decision_snapshot->'exit_lifecycle'->>'exit_policy', 'fixed-10-v1')
         AS exit_policy,
       p.decision_snapshot->'exit_lifecycle'->>'fixed_atr14' AS atr14,
       p.published_at, p.valid_from, p.expires_at, p.state,
       p.entry_trigger, p.maximum_entry, p.initial_stop, p.quantity,
       p.decision_snapshot->>'portfolio_policy_version' AS portfolio_policy_version,
       EXISTS (SELECT 1 FROM order_intents oi
               WHERE oi.trade_plan_id = p.id AND oi.purpose = 'ENTRY'
                 AND oi.created_at <= CAST(:as_of AS timestamptz)) AS has_entry_intent,
       (SELECT min(e.occurred_at) FROM paper_exit_events e
        WHERE e.trade_plan_id = p.id AND e.phase = 'CLOSED'
          AND e.occurred_at <= CAST(:as_of AS timestamptz)) AS closed_at,
       (SELECT min(a.occurred_at) FROM audit_events a
        WHERE a.action = 'PAPER_ENTRY_PLAN_CLAIMED'
          AND a.event_data->>'trade_plan_id' = CAST(p.id AS text)
          AND a.occurred_at <= CAST(:as_of AS timestamptz)) AS claimed_at,
       term.action AS terminal_action, term.reason_codes AS terminal_reason_codes,
       term.occurred_at AS terminal_at
FROM trade_plans p
JOIN signals s ON s.id = p.signal_id
JOIN instruments i ON i.id = s.instrument_id
JOIN strategy_versions v ON v.id = s.strategy_version_id
LEFT JOIN LATERAL (
  SELECT a.action, a.event_data->'reason_codes' AS reason_codes, a.occurred_at
  FROM audit_events a
  WHERE a.entity_type = 'trade_plan' AND a.entity_id = p.id
    AND a.event_data->'reason_codes' IS NOT NULL
    AND a.occurred_at <= CAST(:as_of AS timestamptz)
  ORDER BY a.occurred_at DESC, a.id DESC
  LIMIT 1
) term ON true
WHERE {ee._PLAN_SCOPE}
ORDER BY p.published_at, p.id
"""


def _uuid(n: int) -> str:
    return f"00000000-0000-0000-0000-{n:012d}"


PLAN_NO_CLAIM, PLAN_TWO_CLAIMS, PLAN_LATE_CLAIM = _uuid(101), _uuid(102), _uuid(103)
PLAN_NAMES_OTHER, PLAN_NAMED, PLAN_OTHER_PORTFOLIO = _uuid(104), _uuid(105), _uuid(106)
PLAN_OUT_OF_RANGE = _uuid(107)


@pytest.fixture
def engine() -> Iterator[Any]:
    url = make_url(os.environ["DATABASE_URL"])
    assert url.host in {"integration-postgres", "localhost", "127.0.0.1"}
    made = create_engine(url)
    yield made
    made.dispose()


def _seed(connection: Connection) -> None:
    """TEMP tables shadow the real ones for this transaction; rollback drops them."""
    statements = [
        "CREATE TEMP TABLE instruments (id uuid, symbol text)",
        "CREATE TEMP TABLE strategy_versions (id uuid, strategy_id text, version text)",
        "CREATE TEMP TABLE signals (id uuid, instrument_id uuid, strategy_version_id uuid,"
        " signal_session date)",
        "CREATE TEMP TABLE trade_plans (id uuid, signal_id uuid, portfolio text,"
        " published_at timestamptz, valid_from timestamptz, expires_at timestamptz,"
        " state text, entry_trigger numeric, maximum_entry numeric, initial_stop numeric,"
        " quantity numeric, decision_snapshot jsonb)",
        "CREATE TEMP TABLE order_intents (id uuid, trade_plan_id uuid, purpose text,"
        " created_at timestamptz)",
        "CREATE TEMP TABLE paper_exit_events (trade_plan_id uuid, phase text,"
        " occurred_at timestamptz)",
        "CREATE TEMP TABLE audit_events (id uuid, actor text, action text, entity_type text,"
        " entity_id uuid, event_data jsonb, occurred_at timestamptz)",
        f"INSERT INTO instruments VALUES ('{_uuid(1)}', 'AAA'), ('{_uuid(2)}', 'BBB')",
        f"INSERT INTO strategy_versions VALUES ('{_uuid(3)}', 'champion', 'v1')",
    ]
    for statement in statements:
        connection.execute(text(statement))
    plans = [
        # (plan, portfolio, published_at, state)
        (PLAN_NO_CLAIM, "CHAMPION_PAPER", "2026-11-02 21:00+00", "EXPIRED"),
        (PLAN_TWO_CLAIMS, "CHAMPION_PAPER", "2026-11-03 21:00+00", "CLOSED"),
        (PLAN_LATE_CLAIM, "CHAMPION_PAPER", "2026-11-04 21:00+00", "ACTIVE"),
        (PLAN_NAMES_OTHER, "CHAMPION_PAPER", "2026-11-05 21:00+00", "EXPIRED"),
        (PLAN_NAMED, "CHAMPION_PAPER", "2026-11-05 21:00+00", "ACTIVE"),
        (PLAN_OTHER_PORTFOLIO, "OTHER", "2026-11-05 21:00+00", "ACTIVE"),
        (PLAN_OUT_OF_RANGE, "CHAMPION_PAPER", "2026-10-20 21:00+00", "ACTIVE"),
    ]
    for index, (plan, portfolio, published, state) in enumerate(plans):
        signal = _uuid(200 + index)
        instrument = _uuid(1 + index % 2)
        connection.execute(text(
            "INSERT INTO signals VALUES (:id, :instrument, :version, :session)"),
            {"id": signal, "instrument": instrument, "version": _uuid(3),
             "session": date(2026, 11, 1 + index)})
        snapshot = {"exit_lifecycle": {"exit_policy": "conditional-hold-v1",
                                       "fixed_atr14": "1.25"},
                    "portfolio_policy_version": "sizing-v2"} if index % 2 else {}
        connection.execute(text(
            "INSERT INTO trade_plans VALUES (:id, :signal, :portfolio, :published,"
            " CAST(:published AS timestamptz) + interval '1 day',"
            " CAST(:published AS timestamptz) + interval '3 days', :state, 50.5, 51, 48,"
            " 100, CAST(:snapshot AS jsonb))"),
            {"id": plan, "signal": signal, "portfolio": portfolio, "published": published,
             "state": state, "snapshot": json.dumps(snapshot)})
    connection.execute(text(
        "INSERT INTO order_intents VALUES "
        f"('{_uuid(301)}', '{PLAN_TWO_CLAIMS}', 'ENTRY', '2026-11-04 15:00+00'),"
        f"('{_uuid(302)}', '{PLAN_LATE_CLAIM}', 'ENTRY', '2026-11-10 22:00+00'),"
        f"('{_uuid(303)}', '{PLAN_NAMES_OTHER}', 'ENTRY', '2026-11-06 15:00+00')"))
    connection.execute(text(
        "INSERT INTO paper_exit_events VALUES "
        f"('{PLAN_TWO_CLAIMS}', 'INITIAL_PROTECTION', '2026-11-04 15:01+00'),"
        f"('{PLAN_TWO_CLAIMS}', 'CLOSED', '2026-11-07 15:00+00')"))
    claim = "PAPER_ENTRY_PLAN_CLAIMED"
    events = [
        # Two claims for one plan: the earlier one wins.
        (401, claim, "order_intent", _uuid(301), {"trade_plan_id": PLAN_TWO_CLAIMS},
         "2026-11-04 15:00+00"),
        (402, claim, "order_intent", _uuid(301), {"trade_plan_id": PLAN_TWO_CLAIMS},
         "2026-11-04 14:59+00"),
        # Only claim after as_of: ignored.
        (403, claim, "order_intent", _uuid(302), {"trade_plan_id": PLAN_LATE_CLAIM},
         "2026-11-10 22:00+00"),
        # Written for one plan's intent but naming another plan: counts for the named one.
        (404, claim, "order_intent", _uuid(303), {"trade_plan_id": PLAN_NAMED},
         "2026-11-06 15:00+00"),
        # Names a plan that does not exist; no trade_plan_id at all.
        (405, claim, "order_intent", _uuid(303), {"trade_plan_id": _uuid(999)},
         "2026-11-06 15:00+00"),
        (406, claim, "order_intent", _uuid(303), {"other": "x"}, "2026-11-06 15:00+00"),
        # Another action naming a plan: not a claim.
        (407, "PAPER_ENTRY_SUBMITTED", "order_intent", _uuid(301),
         {"trade_plan_id": PLAN_NO_CLAIM}, "2026-11-03 15:00+00"),
        # Claims of plans outside the scope.
        (408, claim, "order_intent", _uuid(304), {"trade_plan_id": PLAN_OTHER_PORTFOLIO},
         "2026-11-06 15:00+00"),
        (409, claim, "order_intent", _uuid(305), {"trade_plan_id": PLAN_OUT_OF_RANGE},
         "2026-10-21 15:00+00"),
        # Terminal (LATERAL) evidence keyed by plan; two rows, the later one wins.
        (410, "PAPER_TRADE_PLAN_EXPIRED", "trade_plan", PLAN_NO_CLAIM,
         {"reason_codes": ["ENTRY_WINDOW_EXPIRED"]}, "2026-11-05 21:00+00"),
        (411, "PAPER_TRADE_PLAN_CANCELED", "trade_plan", PLAN_NO_CLAIM,
         {"reason_codes": ["SETUP_PRICE_FLOOR_BREACHED"]}, "2026-11-05 20:00+00"),
        (412, "PAPER_TRADE_PLAN_EXPIRED", "trade_plan", PLAN_NAMES_OTHER,
         {"reason_codes": []}, "2026-11-08 21:00+00"),
    ]
    for number, action, entity_type, entity_id, data, at in events:
        connection.execute(text(
            "INSERT INTO audit_events VALUES (:id, 'test', :action, :entity_type,"
            " :entity_id, CAST(:data AS jsonb), :at)"),
            {"id": _uuid(number), "action": action, "entity_type": entity_type,
             "entity_id": entity_id, "data": json.dumps(data), "at": at})
    # Unrelated volume so the comparison is not over a toy table only.
    connection.execute(text(
        "INSERT INTO audit_events SELECT gen_random_uuid(), 'test', 'OTHER_ACTION',"
        " 'order_intent', gen_random_uuid(),"
        " jsonb_build_object('trade_plan_id', CAST(gen_random_uuid() AS text)),"
        " TIMESTAMPTZ '2026-11-01 00:00+00' + n * interval '1 minute'"
        " FROM generate_series(1, 3000) AS n"))


def _rows(connection: Connection, sql: str) -> list[dict[str, Any]]:
    return [dict(row) for row in connection.execute(text(sql), PARAMS).mappings()]


def test_new_plans_sql_returns_exactly_the_old_rows(engine) -> None:
    assert ee.PLANS_SQL != OLD_PLANS_SQL
    with engine.connect() as connection, connection.begin() as transaction:
        _seed(connection)
        old, new = _rows(connection, OLD_PLANS_SQL), _rows(connection, ee.PLANS_SQL)
        assert [list(row) for row in new] == [list(row) for row in old]  # columns, in order
        assert new == old  # every row and column
        claimed = {row["plan_id"]: row["claimed_at"] for row in new}
        assert claimed == {
            PLAN_NO_CLAIM: None,
            PLAN_TWO_CLAIMS: datetime(2026, 11, 4, 14, 59, tzinfo=UTC),
            PLAN_LATE_CLAIM: None,
            PLAN_NAMES_OTHER: None,
            PLAN_NAMED: datetime(2026, 11, 6, 15, tzinfo=UTC),
        }
        terminal = {row["plan_id"]: row["terminal_action"] for row in new}
        assert terminal[PLAN_NO_CLAIM] == "PAPER_TRADE_PLAN_EXPIRED"
        # The same rows through the shared reader that every caller uses.
        collected = ee.collect_plan_rows(
            lambda sql, bind: [dict(r) for r in connection.execute(text(sql), bind).mappings()]
            if sql == ee.PLANS_SQL else [],
            start_date=PARAMS["start_date"], end_date=PARAMS["end_date"], as_of=AS_OF,
            replay=False)
        by_id = {row.plan_id: row.claimed_at for row in (*collected.rows, *collected.open_rows)}
        assert by_id == claimed
        transaction.rollback()


def _audit_scans(node: dict[str, Any], inside_subplan: bool = False) -> list[bool]:
    """For every audit_events scan in a JSON plan: is it inside a SubPlan?"""
    inside = inside_subplan or node.get("Parent Relationship") == "SubPlan"
    found = [inside] if node.get("Relation Name") == "audit_events" else []
    for child in node.get("Plans", []):
        found += _audit_scans(child, inside)
    return found


def _plan(connection: Connection, sql: str) -> dict[str, Any]:
    explained = connection.execute(text("EXPLAIN (FORMAT JSON) " + sql), PARAMS).scalar_one()
    document = json.loads(explained) if isinstance(explained, str) else explained
    return document[0]["Plan"]


def test_audit_events_is_not_scanned_per_plan_on_the_migrated_schema(engine) -> None:
    """Regression guard: no audit_events read inside a per-row SubPlan."""
    with engine.connect() as connection, connection.begin() as transaction:
        connection.exec_driver_sql("SET TRANSACTION READ ONLY")
        old_scans = _audit_scans(_plan(connection, OLD_PLANS_SQL))
        new_scans = _audit_scans(_plan(connection, ee.PLANS_SQL))
        assert True in old_scans  # the guard does detect the W-15 per-plan subquery
        assert new_scans and True not in new_scans
        transaction.rollback()


CLOSED_INDEX = "ix_paper_exit_events_closed"


def _exit_event_reads(node: dict[str, Any], indexes: frozenset[str],
                      inside_subplan: bool = False) -> list[tuple[bool, str, str | None]]:
    """Every paper_exit_events read in a JSON plan: (inside a SubPlan, node, index)."""
    inside = inside_subplan or node.get("Parent Relationship") == "SubPlan"
    found = []
    if node.get("Relation Name") == "paper_exit_events" or node.get("Index Name") in indexes:
        found.append((inside, node["Node Type"], node.get("Index Name")))
    for child in node.get("Plans", []):
        found += _exit_event_reads(child, indexes, inside)
    return found


def _bad_exit_event_reads(reads: list[tuple[bool, str, str | None]]) -> list[Any]:
    """Reads that are not the partial index: a heap scan or any other index."""
    bad = []
    for read in reads:
        _, node_type, index = read
        if node_type == "Bitmap Heap Scan":
            continue  # judged by its Bitmap Index Scan child
        if index != CLOSED_INDEX:
            bad.append(read)
    return bad


def test_closed_at_uses_the_partial_closed_index_on_the_migrated_schema(engine) -> None:
    """W-31 regression guard: closed_at probes ix_paper_exit_events_closed per plan."""
    with engine.connect() as connection, connection.begin() as transaction:
        indexes = frozenset(connection.execute(text(
            "SELECT indexname FROM pg_indexes WHERE tablename = 'paper_exit_events'")).scalars())
        assert CLOSED_INDEX in indexes  # migration 0049
        # No planner setting is changed: on the empty migrated tables the planner already
        # prefers the partial index (checked with and without enable_seqscan = off).
        reads = _exit_event_reads(_plan(connection, ee.PLANS_SQL), indexes)
        assert reads and all(inside for inside, _, _ in reads)  # the per-plan subquery
        assert any(index == CLOSED_INDEX for _, _, index in reads)
        assert _bad_exit_event_reads(reads) == []
        # The guard detects the pre-0049 shape: without the partial index the subquery
        # reads the plan's exit events through another index. DDL here is rolled back.
        connection.exec_driver_sql(f"DROP INDEX {CLOSED_INDEX}")
        before = _exit_event_reads(_plan(connection, ee.PLANS_SQL), indexes)
        assert before and _bad_exit_event_reads(before)
        transaction.rollback()
