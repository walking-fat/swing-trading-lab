"""CP1-3 a/b export: one read-only snapshot written to the ``cp13-export-v1`` contract.

Specification: docs/reviews/2026-12-14-cp1-3-read-plan.md (AGREED), sections 3 (E1-E6) and 8
(C2 coverage counts, C4 snapshot, C5 read-(b) projection). The contract is
``scripts.cp13_schema``: file names, columns, kinds, nullability and sort orders come from it,
and every file is validated with its parser before anything is written.

    python -m scripts.cp13_export --out /tmp/cp13-export --query-commit <40-hex> \\
        [--planned-extraction-utc 2026-12-29T03:00:00Z]

* One transaction: ``BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY`` on a session opened with
  ``default_transaction_read_only=on``. Every read, the read-(b) projection and the C2 coverage
  counts come from that one snapshot; the transaction is rolled back (it never writes).
* ``DATABASE_URL`` from the environment; it is never printed.
* Stored JSON (``jsonb``) is written as stored (``jsonb::text``), never re-serialized; numeric
  columns are written as ``NUMERIC::text``; timestamps as ISO 8601 in UTC.
* Refuses a non-empty output directory. Files are written only after the snapshot is complete;
  the manifest is written last and the whole export is re-verified with the schema loader.

Rules this script fixes where the contract leaves the source open (reported to the audit):
* Champion population: every read of ``strategy_evaluations`` (E1, E5, the newest-evaluation cut
  behind C2, C3 and read (b), and the release resolution behind E5 members and E6 membership)
  is limited to the registered Champion ``strategy_id`` (``champion_v1.identity.STRATEGY_ID``),
  every historical version kept. E2 and E6 follow from those candidates; evaluation conflict
  events are limited to evaluation keys of that strategy id.
* Session release (E5 release, expected members, E6 membership): with Champion evaluations on
  the session, every one of them must carry the same non-null universe version and exactly one
  ``paper_universe_releases`` row of that session must have ``<policy_version>:
  <decision_hash[:12]>`` equal to it; with no evaluation, the session's release when it has
  exactly one. Anything else (a missing stamp, mixed stamps, no row, several rows) is no dated
  evidence: no release and no member set, and no substitute roster is built.
  ``environment-legacy`` matches no release. Members are ``selection_snapshot.core_symbols``
  plus ``selection_snapshot.dynamic_members[].symbol``.
* Activation at the cut: the latest ``paper_strategy_activation_events`` row (``occurred_at``,
  then ``id``) at or before the newest evaluation of the session, or, for a session with no
  evaluation, at or before the next market session's ``open_at``. ``operating_state`` is that
  row's ``action``.
* Cut times: ``planner_runtime_state`` last-cut start and finish, ``paper_universe_releases``
  creation, and the per-session ``champion_signal_session`` audit markers.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import psycopg
from psycopg.rows import dict_row
from sqlalchemy.engine import make_url

from scripts import cp13_schema as sc
from scripts.cp13_schema import (
    BAR_ADJUSTMENT_BASIS,
    DAILY_BAR_CONFLICT,
    EVALUATION_INPUT_CONFLICT,
    HORIZONS,
    MASSIVE_ENDPOINT,
    MASSIVE_PROVIDER,
    OUTCOME_CUTOFF,
    PLANNER_SESSIONS,
    PRE_WINDOW_SESSIONS,
    PRIORITY_SESSIONS,
    SENSORS,
    WINDOW_END,
    WINDOW_START,
    ExportError,
)
from swing_trading_assistant.ingestion.daily_bars import massive_bar_stamp
from swing_trading_assistant.strategy.champion_v1.identity import STRATEGY_ID

Connection = psycopg.Connection[dict[str, Any]]
Row = dict[str, Any]

BEGIN = "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY"
_COMMIT = re.compile(r"[0-9a-f]{40}")
_MS_PER_DAY = 86_400_000
FORWARD_SESSIONS = max(HORIZONS)


class Verbatim(str):
    """JSON text written into a row exactly as stored (``jsonb::text``)."""


# ================================================================================ encoding


def _encode(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, Verbatim):
        return str(value)
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ExportError("naive timestamp from the database")
        return json.dumps(value.astimezone(UTC).isoformat())
    if isinstance(value, date):
        return json.dumps(value.isoformat())
    if isinstance(value, str):
        return json.dumps(value)
    raise ExportError(f"cannot encode {type(value).__name__}")


def _verbatim(value: str | None) -> Verbatim | None:
    return None if value is None else Verbatim(value)


def render_file(name: str, rows: Iterable[Row]) -> bytes:
    """Encode, sort by the declared key and validate with the schema's own parser."""
    spec = sc.FILES[name]
    kinds = {column.name: column.kind for column in spec.columns}
    keyed: list[tuple[tuple[Any, ...], str]] = []
    for row in rows:
        if set(row) != set(spec.column_names):
            raise ExportError(f"{name}: export row columns differ from the schema")
        fragments = {column: _encode(row[column]) for column in spec.column_names}
        try:
            key = tuple(
                sc.PARSERS[kinds[column]](json.loads(fragments[column]))
                for column in spec.sort_key
            )
        except (ValueError, TypeError) as error:
            raise ExportError(f"{name}: sort column unparseable ({error})") from error
        line = "{" + ",".join(
            f"{json.dumps(column)}:{fragments[column]}" for column in spec.column_names
        ) + "}"
        keyed.append((key, line))
    keyed.sort(key=lambda item: item[0])
    lines = [line.encode("utf-8") for _, line in keyed]
    sc.parse_rows(spec, lines)  # types, nulls, sort order and uniqueness; raises ExportError
    return b"".join(line + b"\n" for line in lines)


# ================================================================================= reading


def _all(connection: Connection, query: str, params: Mapping[str, Any] | None = None) -> list[Row]:
    with connection.cursor() as cursor:
        cursor.execute(query, params or {})
        return list(cursor.fetchall())


def _release_key(row: Mapping[str, Any]) -> str:
    return f"{row['policy_version']}:{row['decision_hash'][:12]}"


def _members(snapshot_text: str) -> set[str] | None:
    snapshot = json.loads(snapshot_text)
    if not isinstance(snapshot, dict):
        return None
    core = snapshot.get("core_symbols")
    dynamic = snapshot.get("dynamic_members")
    if not isinstance(core, list) or not isinstance(dynamic, list):
        return None
    symbols: list[Any] = [*core, *(item.get("symbol") if isinstance(item, dict) else None
                                   for item in dynamic)]
    if any(not isinstance(symbol, str) or not symbol.strip() for symbol in symbols):
        return None
    return {symbol.strip().upper() for symbol in symbols}


@dataclass(frozen=True, slots=True)
class SessionRelease:
    key: str | None
    row: Row | None


def _session_release(
    session: date, releases: Sequence[Row], versions: set[str | None]
) -> SessionRelease:
    """The session's dated release; ``versions`` holds every Champion evaluation's stamp.

    With evaluations: one non-null stamp on all of them (``None`` is a missing stamp and
    disqualifies the session) and exactly one release whose key equals it. Without: the
    session's release when it has exactly one. Otherwise no release and no member set.
    """
    if versions:
        if len(versions) != 1:  # mixed stamps, or a stamp missing on some evaluation
            return SessionRelease(None, None)
        (key,) = versions
        if key is None:  # no evaluation carries a universe version
            return SessionRelease(None, None)
        matching = [row for row in releases if _release_key(row) == key]
        return SessionRelease(key, matching[0] if len(matching) == 1 else None)
    if len(releases) == 1:
        return SessionRelease(_release_key(releases[0]), releases[0])
    return SessionRelease(None, None)


_VERSIONS_SQL = """
    SELECT i.symbol, b.instrument_id::text AS instrument_id, b.session_date,
           'daily_bars' AS version_kind, b.id::text AS version_id, b.provider,
           b.adjustment_basis, b.quality_status, b.is_complete, b.raw_content_hash,
           b.raw_payload_id::text AS raw_payload_id, b.ingested_at AS version_at,
           b.open::text AS open, b.high::text AS high, b.low::text AS low,
           b.close::text AS close, b.volume::text AS volume
    FROM daily_bars b JOIN instruments i ON i.id = b.instrument_id
    WHERE {where_b}
    UNION ALL
    SELECT i.symbol, r.instrument_id::text, r.session_date,
           'daily_bar_revisions', r.id::text, r.provider,
           r.adjustment_basis, NULL, NULL, r.raw_content_hash,
           r.raw_payload_id::text, r.observed_at,
           r.open::text, r.high::text, r.low::text, r.close::text, r.volume::text
    FROM daily_bar_revisions r JOIN instruments i ON i.id = r.instrument_id
    WHERE {where_r}
"""

# The bar-version columns shared by e4_sensor_bars (after symbol, instrument_id) and E6.
_BAR_VERSION_COLUMNS = sc.FILES["e4_sensor_bars.jsonl"].column_names[2:]


def _bar_version(row: Row) -> Row:
    return {column: row[column] for column in _BAR_VERSION_COLUMNS}


def _raw_bars(
    connection: Connection, versions: Sequence[Row]
) -> tuple[dict[tuple[str, str], str], dict[str, datetime]]:
    """C1: (payload id, raw content hash) -> the stored raw bar object text; payload times.

    A version's raw bar is the item of its retained payload's ``response.results`` whose
    canonical sha256 (``ingestion/daily_bars.py``, read the way psycopg reads ``jsonb``) equals
    its ``raw_content_hash`` (``shadow_planning_replay.py:378-439``). Items are prefiltered in
    SQL by their ``t`` near the session, then every item of a payload is tried if that fails.
    """
    needs: dict[tuple[str, date], set[str]] = defaultdict(set)
    for row in versions:
        if row["raw_payload_id"] is not None:
            needs[(row["raw_payload_id"], row["session_date"])].add(row["raw_content_hash"])
    payload_ids = sorted({pid for pid, _ in needs})
    if not payload_ids:
        return {}, {}
    retrieved = {
        row["id"]: row["retrieved_at"]
        for row in _all(
            connection,
            "SELECT id::text AS id, retrieved_at FROM raw_provider_payloads "
            "WHERE id = ANY(%(ids)s::uuid[])",
            {"ids": payload_ids},
        )
    }
    found: dict[tuple[str, str], str] = {}

    def match(rows: Iterable[Row]) -> None:
        for row in rows:
            text = row["item"]
            digest = hashlib.sha256(
                json.dumps(json.loads(text), sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest()
            found.setdefault((row["pid"], digest), text)

    elements = """
        CROSS JOIN LATERAL jsonb_array_elements(
          CASE WHEN jsonb_typeof(p.payload->'response'->'results') = 'array'
               THEN p.payload->'response'->'results' ELSE '[]'::jsonb END) AS e(value)
    """
    keys = sorted(needs)
    epoch = date(1970, 1, 1)
    match(
        _all(
            connection,
            f"""
            SELECT w.pid::text AS pid, e.value::text AS item
            FROM unnest(%(pids)s::uuid[], %(lo)s::bigint[], %(hi)s::bigint[]) AS w(pid, lo, hi)
            JOIN raw_provider_payloads p ON p.id = w.pid
            {elements}
            WHERE jsonb_typeof(e.value->'t') = 'number'
              AND (e.value->>'t')::numeric BETWEEN w.lo AND w.hi
            """,
            {
                "pids": [pid for pid, _ in keys],
                "lo": [((d - epoch).days - 1) * _MS_PER_DAY for _, d in keys],
                "hi": [((d - epoch).days + 2) * _MS_PER_DAY for _, d in keys],
            },
        )
    )
    missing = sorted(
        {pid for (pid, _), hashes in needs.items() for h in hashes if (pid, h) not in found}
        & set(retrieved)
    )
    if missing:
        match(
            _all(
                connection,
                f"""
                SELECT p.id::text AS pid, e.value::text AS item
                FROM raw_provider_payloads p {elements}
                WHERE p.id = ANY(%(ids)s::uuid[])
                """,
                {"ids": missing},
            )
        )
    return found, retrieved


def _c2_counts(
    window: Sequence[date],
    calendar: Sequence[date],
    payloads: Sequence[Row],
    newest: Mapping[date, datetime],
) -> list[Row]:
    """C2 items 1 and 2 with explicit zeros (the analysis derives the other three)."""
    index = {value: position for position, value in enumerate(calendar)}
    rows: list[Row] = []
    for session in window:
        position = index[session]
        start = (
            calendar[position + 1 - PLANNER_SESSIONS].isoformat()
            if position + 1 >= PLANNER_SESSIONS
            else None
        )
        for symbol in SENSORS:
            matching = [
                row
                for row in payloads
                if start is not None
                and row["provider"] == MASSIVE_PROVIDER
                and row["endpoint"] == MASSIVE_ENDPOINT
                and row["symbol"] == symbol
                and isinstance(row["request"], dict)
                and set(row["request"]) == {"symbol", "start", "end", "adjusted"}
                and row["request"]["symbol"] == symbol
                and row["request"]["adjusted"] is True
                and row["request"]["start"] == start
                and row["request"]["end"] == session.isoformat()
            ]
            cut = newest.get(session)
            rows.append(
                {
                    "signal_session": session,
                    "symbol": symbol,
                    "matching_request_payloads": len(matching),
                    "eligible_by_cut": sum(
                        1 for row in matching if cut is not None and row["retrieved_at"] <= cut
                    ),
                }
            )
    return rows


def _in_b_scope(row: Row, newest: Mapping[date, datetime]) -> bool:
    """C5: a sensor payload of a window cut, retrieved by that cut, with no later bar."""
    request = row["request"]
    if not isinstance(request, dict) or request.get("symbol") != row["symbol"]:
        return False
    try:
        end = sc.parse_date(request.get("end"))
    except ValueError:
        return False
    if not WINDOW_START <= end <= WINDOW_END or end not in newest:
        return False
    if row["retrieved_at"] > newest[end]:
        return False
    response = row["parsed"].get("response")
    results = response.get("results") if isinstance(response, dict) else None
    for item in results if isinstance(results, list) else []:
        try:
            stamp = massive_bar_stamp(item["t"]) if isinstance(item, dict) else None
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        if stamp is not None and stamp.session_date > WINDOW_END:
            return False
    return True


@dataclass(frozen=True, slots=True)
class Snapshot:
    snapshot_utc: datetime
    transaction_snapshot: str
    files: dict[str, list[Row]]


def read_snapshot(connection: Connection) -> Snapshot:
    """Every read in one REPEATABLE READ READ ONLY transaction (rolled back at the end)."""
    if not connection.autocommit:
        raise ExportError("the export needs an autocommit connection to issue its own BEGIN")
    connection.execute(BEGIN)
    try:
        return _read(connection)
    finally:
        connection.execute("ROLLBACK")


def _read(connection: Connection) -> Snapshot:
    (state,) = _all(
        connection,
        "SELECT clock_timestamp() AS snapshot_utc,"
        " pg_current_snapshot()::text AS transaction_snapshot,"
        " current_setting('transaction_isolation') AS isolation,"
        " current_setting('transaction_read_only') AS read_only",
    )
    if state["isolation"] != "repeatable read" or state["read_only"] != "on":
        raise ExportError("the snapshot transaction is not REPEATABLE READ READ ONLY")
    files: dict[str, list[Row]] = {name: [] for name in sc.FILES}

    # ---------------------------------------------------------------------- E3 calendar
    calendar_rows = _all(
        connection,
        """
        (SELECT session_date, open_at, close_at FROM market_sessions
         WHERE session_date < %(start)s ORDER BY session_date DESC LIMIT %(pre)s)
        UNION ALL
        (SELECT session_date, open_at, close_at FROM market_sessions
         WHERE session_date BETWEEN %(start)s AND %(cutoff)s)
        ORDER BY session_date
        """,
        {"start": WINDOW_START, "pre": PRE_WINDOW_SESSIONS, "cutoff": OUTCOME_CUTOFF},
    )
    if not calendar_rows:
        raise ExportError("market_sessions holds no session in the export range")
    files["e3_calendar.jsonl"] = [dict(row) for row in calendar_rows]
    calendar = [row["session_date"] for row in calendar_rows]
    opens = {row["session_date"]: row["open_at"] for row in calendar_rows}
    index = {value: position for position, value in enumerate(calendar)}
    window = [d for d in calendar if WINDOW_START <= d <= WINDOW_END]
    first, last = calendar[0], calendar[-1]

    # --------------------------------------------------------------- E5 evaluations, E1
    evaluations = _all(
        connection,
        """
        SELECT e.id::text AS evaluation_id, e.instrument_id::text AS instrument_id, i.symbol,
               e.signal_session, e.created_at, e.strategy_version_id::text AS strategy_version_id,
               v.strategy_id, v.version AS sv_version, v.parameter_hash AS sv_parameter_hash,
               v.code_hash AS sv_code_hash, e.input_hash, e.decision_hash, e.status,
               COALESCE(jsonb_typeof(d.ds->'candidate'), 'null') <> 'null' AS candidate_present,
               d.ds->>'strategy_version' AS ds_strategy_version,
               d.ds->>'parameter_hash' AS ds_parameter_hash,
               d.ds->>'code_hash' AS ds_code_hash,
               d.ds->>'effective_regime' AS effective_regime,
               (d.ds->'features'->'regime_history')::text AS regime_history,
               (d.ds->'features'->'priority')::text AS priority,
               (d.ds->'candidate'->'confirmation_count')::text AS candidate_confirmation_count,
               d.ds->'candidate'->>'entry_trigger' AS candidate_entry_trigger,
               d.ds->'candidate'->>'maximum_entry' AS candidate_maximum_entry,
               d.ds->'candidate'->>'initial_stop' AS candidate_initial_stop,
               (d.ds->'bar_content_hashes')::text AS bar_content_hashes,
               (d.ds->'portfolio_selection'->'reason_codes')::text AS reason_codes,
               (d.ds->'portfolio_selection'->'selection_rank')::text AS selection_rank,
               (d.ds->'rejection_reasons')::text AS rejection_reasons,
               d.ds->'features'->'universe'->>'version' AS universe_version,
               d.ds->'features'->'universe'->>'bucket' AS universe_bucket,
               d.ds->'features'->'universe'->'origin'->>'tier' AS universe_tier,
               (d.ds->'features'->'universe'->'sector')::text AS sector
        FROM strategy_evaluations e
        CROSS JOIN LATERAL (SELECT e.decision_snapshot AS ds) AS d
        JOIN instruments i ON i.id = e.instrument_id
        JOIN strategy_versions v ON v.id = e.strategy_version_id
        WHERE e.signal_session BETWEEN %(start)s AND %(end)s
          AND v.strategy_id = %(strategy_id)s
        """,
        {"start": WINDOW_START, "end": WINDOW_END, "strategy_id": STRATEGY_ID},
    )
    newest: dict[date, datetime] = {}
    for row in evaluations:
        session = row["signal_session"]
        newest[session] = max(newest.get(session, row["created_at"]), row["created_at"])
        files["e5_evaluations.jsonl"].append(
            {
                "signal_session": session,
                "evaluation_id": row["evaluation_id"],
                "instrument_id": row["instrument_id"],
                "symbol": row["symbol"],
                "strategy_id": row["strategy_id"],
                "strategy_version": row["sv_version"],
                "parameter_hash": row["sv_parameter_hash"],
                "code_hash": row["sv_code_hash"],
                "status": row["status"],
                "created_at": row["created_at"],
                "candidate_present": row["candidate_present"],
                "effective_regime": row["effective_regime"],
                "regime_history": _verbatim(row["regime_history"]),
            }
        )
        if row["symbol"] in SENSORS:
            files["e5_sensor_evaluations.jsonl"].append(
                {
                    "signal_session": session,
                    "symbol": row["symbol"],
                    "evaluation_id": row["evaluation_id"],
                    "created_at": row["created_at"],
                    "bar_content_hashes": _verbatim(row["bar_content_hashes"]),
                }
            )
        if row["candidate_present"]:
            files["e1_candidates.jsonl"].append(
                {
                    "evaluation_id": row["evaluation_id"],
                    "instrument_id": row["instrument_id"],
                    "symbol": row["symbol"],
                    "signal_session": session,
                    "created_at": row["created_at"],
                    "strategy_version_id": row["strategy_version_id"],
                    "strategy_id": row["strategy_id"],
                    "strategy_version": row["ds_strategy_version"],
                    "parameter_hash": row["ds_parameter_hash"],
                    "code_hash": row["ds_code_hash"],
                    "input_hash": row["input_hash"],
                    "decision_hash": row["decision_hash"],
                    "status": row["status"],
                    "priority": _verbatim(row["priority"]),
                    "candidate_confirmation_count": _verbatim(
                        row["candidate_confirmation_count"]
                    ),
                    "candidate_entry_trigger": row["candidate_entry_trigger"],
                    "candidate_maximum_entry": row["candidate_maximum_entry"],
                    "candidate_initial_stop": row["candidate_initial_stop"],
                    "bar_content_hashes": _verbatim(row["bar_content_hashes"]),
                    "reason_codes": _verbatim(row["reason_codes"]),
                    "selection_rank": _verbatim(row["selection_rank"]),
                    "rejection_reasons": _verbatim(row["rejection_reasons"]),
                    "universe_version": row["universe_version"],
                    "universe_bucket": row["universe_bucket"],
                    "universe_tier": row["universe_tier"],
                    "sector": _verbatim(row["sector"]),
                }
            )
    candidates = [row for row in evaluations if row["candidate_present"]]
    candidate_ids = [row["evaluation_id"] for row in candidates]

    # ------------------------------------------------------------------------ E2 outcomes
    if candidate_ids:
        files["e2_outcomes.jsonl"] = _all(
            connection,
            """
            SELECT id::text AS outcome_id, evaluation_id::text AS evaluation_id, basis,
                   signal_session, horizon_sessions::int AS horizon_sessions,
                   close_return::text AS close_return, signal_close::text AS signal_close,
                   horizon_close::text AS horizon_close, observed_through_session, created_at,
                   source_bar_hashes::text AS source_bar_hashes
            FROM shadow_candidate_outcomes WHERE evaluation_id = ANY(%(ids)s::uuid[])
            """,
            {"ids": candidate_ids},
        )
        for row in files["e2_outcomes.jsonl"]:
            row["source_bar_hashes"] = _verbatim(row["source_bar_hashes"])

    # ---------------------------------------------------------------------- E4 sensors
    files["e4_sensor_bars.jsonl"] = _all(
        connection,
        _VERSIONS_SQL.format(
            where_b="i.symbol = ANY(%(symbols)s) AND b.session_date BETWEEN %(first)s AND %(last)s",
            where_r="i.symbol = ANY(%(symbols)s) AND r.session_date BETWEEN %(first)s AND %(last)s",
        ),
        {"symbols": list(SENSORS), "first": first, "last": last},
    )
    payloads = _all(
        connection,
        """
        SELECT id::text AS payload_id, provider, endpoint, content_hash, retrieved_at,
               payload->'request'->>'symbol' AS symbol, payload::text AS payload
        FROM raw_provider_payloads
        WHERE payload->'request'->>'symbol' = ANY(%(symbols)s)
        """,
        {"symbols": list(SENSORS)},
    )
    for row in payloads:
        row["parsed"] = json.loads(row["payload"])
        row["request"] = row["parsed"].get("request") if isinstance(row["parsed"], dict) else None
        row["payload"] = Verbatim(row["payload"])
    payload_columns = sc.FILES["e4_sensor_payloads.jsonl"].column_names
    files["e4_sensor_payloads.jsonl"] = [
        {column: row[column] for column in payload_columns} for row in payloads
    ]
    files["e4_sensor_request_counts.jsonl"] = _c2_counts(window, calendar, payloads, newest)

    # ----------------------------------------------- releases (E5 releases, members; E6)
    releases_by_session: dict[date, list[Row]] = defaultdict(list)
    for row in _all(
        connection,
        """
        SELECT signal_session, policy_version, decision_hash, created_at,
               selection_snapshot::text AS selection_snapshot, to_jsonb(r)::text AS release
        FROM paper_universe_releases r
        WHERE signal_session BETWEEN %(start)s AND %(cutoff)s
        """,
        {"start": WINDOW_START, "cutoff": OUTCOME_CUTOFF},
    ):
        releases_by_session[row["signal_session"]].append(row)
    versions_by_session: dict[date, set[str | None]] = defaultdict(set)
    for row in _all(
        connection,
        """
        SELECT DISTINCT e.signal_session,
               e.decision_snapshot->'features'->'universe'->>'version' AS universe_version
        FROM strategy_evaluations e JOIN strategy_versions v ON v.id = e.strategy_version_id
        WHERE e.signal_session BETWEEN %(start)s AND %(cutoff)s
          AND v.strategy_id = %(strategy_id)s
        """,
        {"start": WINDOW_START, "cutoff": OUTCOME_CUTOFF, "strategy_id": STRATEGY_ID},
    ):
        versions_by_session[row["signal_session"]].add(row["universe_version"])
    session_releases = {
        d: _session_release(d, releases_by_session.get(d, []), versions_by_session.get(d, set()))
        for d in calendar
        if d >= WINDOW_START
    }
    members: dict[date, set[str] | None] = {
        d: None if r.row is None else _members(r.row["selection_snapshot"])
        for d, r in session_releases.items()
    }
    for session in window:
        release = session_releases[session]
        files["e5_session_releases.jsonl"].append(
            {
                "signal_session": session,
                "release_key": release.key,
                "release": None if release.row is None else Verbatim(release.row["release"]),
            }
        )
        for symbol in sorted(members[session] or ()):
            files["e5_expected_members.jsonl"].append({"signal_session": session, "symbol": symbol})

    # ----------------------------------------------------------------------- activation
    activations = _all(
        connection,
        """
        SELECT id::text AS id, action, reason_codes::text AS reason_codes, occurred_at
        FROM paper_strategy_activation_events ORDER BY occurred_at, id
        """,
    )
    for session in window:
        position = index[session]
        cut = newest.get(session) or (
            opens[calendar[position + 1]] if position + 1 < len(calendar) else None
        )
        latest = None
        for event in activations:
            if cut is not None and event["occurred_at"] <= cut:
                latest = event
        files["e5_activation.jsonl"].append(
            {
                "signal_session": session,
                "activation_event_id": None if latest is None else latest["id"],
                "operating_state": None if latest is None else latest["action"],
                "reason_codes": None if latest is None else Verbatim(latest["reason_codes"]),
            }
        )

    # ------------------------------------------------------------------- conflict events
    files["e5_conflict_events.jsonl"] = _all(
        connection,
        r"""
        SELECT id::text AS event_id, action, occurred_at, entity_id::text AS entity_id,
               event_data->>'evaluation_key' AS evaluation_key,
               event_data->>'symbol' AS symbol, event_data->>'session' AS session
        FROM audit_events
        WHERE (action = %(evaluation)s
               AND starts_with(event_data->>'evaluation_key', %(strategy_prefix)s)
               AND event_data->>'evaluation_key' ~ ':[0-9]{4}-[0-9]{2}-[0-9]{2}$'
               AND right(event_data->>'evaluation_key', 10) BETWEEN %(start)s AND %(end)s)
           OR (action = %(bar)s
               AND event_data->>'session' ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'
               AND event_data->>'session' BETWEEN %(first)s AND %(end)s)
        """,
        {
            "evaluation": EVALUATION_INPUT_CONFLICT,
            "strategy_prefix": f"{STRATEGY_ID}:",
            "bar": DAILY_BAR_CONFLICT,
            "start": WINDOW_START.isoformat(),
            "end": WINDOW_END.isoformat(),
            "first": first.isoformat(),
        },
    )

    # ------------------------------------------------------------------------- cut times
    cut_rows: list[Row] = []
    for row in _all(
        connection,
        """
        SELECT release_key, last_cut_signal_session, last_cut_started_at, last_cut_finished_at
        FROM planner_runtime_state
        WHERE last_cut_signal_session BETWEEN %(start)s AND %(end)s
        """,
        {"start": WINDOW_START, "end": WINDOW_END},
    ):
        for column in ("last_cut_started_at", "last_cut_finished_at"):
            if row[column] is not None:
                cut_rows.append(
                    {
                        "signal_session": row["last_cut_signal_session"],
                        "cut_kind": f"planner_runtime_state.{column}:{row['release_key']}",
                        "recorded_at": row[column],
                    }
                )
    for session in window:
        for row in releases_by_session.get(session, []):
            cut_rows.append(
                {
                    "signal_session": session,
                    "cut_kind": f"paper_universe_releases.created_at:{_release_key(row)}",
                    "recorded_at": row["created_at"],
                }
            )
    for row in _all(
        connection,
        r"""
        SELECT action, idempotency_key, occurred_at,
               right(idempotency_key, 10)::date AS signal_session
        FROM audit_events
        WHERE entity_type = 'champion_signal_session'
          AND idempotency_key ~ ':[0-9]{4}-[0-9]{2}-[0-9]{2}$'
          AND right(idempotency_key, 10) BETWEEN %(start)s AND %(end)s
        """,
        {"start": WINDOW_START.isoformat(), "end": WINDOW_END.isoformat()},
    ):
        cut_rows.append(
            {
                "signal_session": row["signal_session"],
                "cut_kind": f"audit_events.{row['action']}:{row['idempotency_key']}",
                "recorded_at": row["occurred_at"],
            }
        )
    files["e3_cut_times.jsonl"] = cut_rows

    # ---------------------------------------------------------------------- E6
    instrument_ids = sorted({row["instrument_id"] for row in candidates})
    windows: dict[str, list[date]] = {}
    forwards: dict[str, list[date]] = {}
    for row in candidates:
        signal_at = index.get(row["signal_session"])
        if signal_at is None:
            continue
        windows[row["evaluation_id"]] = (
            calendar[signal_at + 1 - PRIORITY_SESSIONS : signal_at + 1]
            if signal_at + 1 >= PRIORITY_SESSIONS
            else []
        )
        forwards[row["evaluation_id"]] = [
            d for d in calendar[signal_at + 1 : signal_at + 1 + FORWARD_SESSIONS]
            if d <= OUTCOME_CUTOFF
        ]
    if instrument_ids:
        versions = _all(
            connection,
            _VERSIONS_SQL.format(
                where_b="b.instrument_id = ANY(%(ids)s::uuid[])"
                " AND b.session_date BETWEEN %(first)s AND %(last)s",
                where_r="r.instrument_id = ANY(%(ids)s::uuid[])"
                " AND r.session_date BETWEEN %(first)s AND %(last)s",
            ),
            {"ids": instrument_ids, "first": first, "last": last},
        )
        by_instrument_session: dict[tuple[str, date], list[Row]] = defaultdict(list)
        for version in versions:
            by_instrument_session[(version["instrument_id"], version["session_date"])].append(
                version
            )
        used = [
            version
            for row in candidates
            for d in windows.get(row["evaluation_id"], [])
            for version in by_instrument_session.get((row["instrument_id"], d), [])
        ]
        raw_items, retrieved = _raw_bars(connection, used)
        valid = {
            (row["instrument_id"], row["session_date"])
            for row in _all(
                connection,
                """
                SELECT instrument_id::text AS instrument_id, session_date FROM daily_bars
                WHERE instrument_id = ANY(%(ids)s::uuid[])
                  AND session_date BETWEEN %(first)s AND %(cutoff)s
                  AND provider = %(provider)s AND adjustment_basis = %(basis)s
                  AND quality_status = 'VALID' AND is_complete = true
                """,
                {
                    "ids": instrument_ids,
                    "first": WINDOW_START,
                    "cutoff": OUTCOME_CUTOFF,
                    "provider": MASSIVE_PROVIDER,
                    "basis": BAR_ADJUSTMENT_BASIS,
                },
            )
        }
        for row in candidates:
            evaluation_id = row["evaluation_id"]
            for d in windows.get(evaluation_id, []):
                for version in by_instrument_session.get((row["instrument_id"], d), []):
                    pid = version["raw_payload_id"]
                    raw = None if pid is None else raw_items.get((pid, version["raw_content_hash"]))
                    files["e6_candidate_bars.jsonl"].append(
                        {
                            "evaluation_id": evaluation_id,
                            **_bar_version(version),
                            "raw_bar": _verbatim(raw),
                            "payload_retrieved_at": None if pid is None else retrieved.get(pid),
                        }
                    )
            symbol = row["symbol"].strip().upper()
            for offset, d in enumerate(forwards.get(evaluation_id, []), start=1):
                files["e6_forward_bars.jsonl"].append(
                    {
                        "evaluation_id": evaluation_id,
                        "forward_index": offset,
                        "session_date": d,
                        "valid_complete_bar": (row["instrument_id"], d) in valid,
                    }
                )
                dated = members.get(d)
                files["e6_membership.jsonl"].append(
                    {
                        "evaluation_id": evaluation_id,
                        "session_date": d,
                        "is_member": None if dated is None else symbol in dated,
                    }
                )

    # --------------------------------------------------------- read-(b) projection (C5)
    files["b_e3_calendar.jsonl"] = [
        dict(row) for row in files["e3_calendar.jsonl"] if row["session_date"] <= WINDOW_END
    ]
    files["b_e4_sensor_payloads.jsonl"] = [
        {column: row[column] for column in payload_columns}
        for row in payloads
        if _in_b_scope(row, newest)
    ]
    files["b_e4_sensor_request_counts.jsonl"] = [
        dict(row) for row in files["e4_sensor_request_counts.jsonl"]
    ]
    files["b_e5_evaluations.jsonl"] = [dict(row) for row in files["e5_evaluations.jsonl"]]
    files["b_e5_sensor_evaluations.jsonl"] = [
        dict(row) for row in files["e5_sensor_evaluations.jsonl"]
    ]
    return Snapshot(state["snapshot_utc"], state["transaction_snapshot"], files)


# ================================================================================= writing


@dataclass(frozen=True, slots=True)
class ExportResult:
    out_dir: Path
    snapshot_utc: datetime
    transaction_snapshot: str
    rows: dict[str, int]


def _check_out_dir(out_dir: Path) -> None:
    if out_dir.exists() and (not out_dir.is_dir() or any(out_dir.iterdir())):
        raise ExportError(f"{out_dir} is not an empty directory; the export never overwrites")


def export(
    connection: Connection,
    out_dir: Path,
    *,
    query_commit: str,
    planned_extraction_utc: datetime | None,
) -> ExportResult:
    if not _COMMIT.fullmatch(query_commit):
        raise ExportError("--query-commit must be 40 lowercase hex characters")
    if planned_extraction_utc is not None and planned_extraction_utc.utcoffset() is None:
        raise ExportError("--planned-extraction-utc must carry a UTC offset")
    _check_out_dir(out_dir)
    snapshot = read_snapshot(connection)
    rendered = {name: render_file(name, snapshot.files[name]) for name in sc.FILES}
    _check_out_dir(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    entries: dict[str, dict[str, Any]] = {}
    for name, data in rendered.items():
        (out_dir / name).write_bytes(data)
        entries[name] = {"sha256": hashlib.sha256(data).hexdigest(), "rows": data.count(b"\n")}
    manifest = {
        "schema_version": sc.SCHEMA_VERSION,
        "snapshot_utc": snapshot.snapshot_utc.astimezone(UTC).isoformat(),
        "planned_extraction_utc": (
            None
            if planned_extraction_utc is None
            else planned_extraction_utc.astimezone(UTC).isoformat()
        ),
        "query_commit": query_commit,
        "files": entries,
    }
    (out_dir / sc.MANIFEST_NAME).write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    sc.load_export(out_dir, tuple(sc.FILES))  # the readers' own verification, end to end
    return ExportResult(
        out_dir,
        snapshot.snapshot_utc,
        snapshot.transaction_snapshot,
        {name: entry["rows"] for name, entry in entries.items()},
    )


def libpq_url(database_url: str) -> str:
    """The SQLAlchemy ``postgresql+psycopg://`` URL as a libpq URL (never printed)."""
    return make_url(database_url).set(drivername="postgresql").render_as_string(
        hide_password=False
    )


def connect(database_url: str) -> Connection:
    return psycopg.connect(
        libpq_url(database_url),
        autocommit=True,
        row_factory=dict_row,
        options="-c default_transaction_read_only=on",
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--out", type=Path, required=True, help="empty or absent directory")
    parser.add_argument("--query-commit", required=True, help="40-hex commit of this script")
    parser.add_argument("--planned-extraction-utc", default=None, help="ISO 8601 with offset")
    args = parser.parse_args(argv)
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        raise SystemExit("CP1-3 export: DATABASE_URL is not set")
    try:
        planned = (
            None
            if args.planned_extraction_utc is None
            else sc.parse_timestamp(args.planned_extraction_utc)
        )
        with connect(database_url) as connection:
            result = export(
                connection,
                args.out,
                query_commit=args.query_commit,
                planned_extraction_utc=planned,
            )
    except (ExportError, ValueError) as error:
        raise SystemExit(f"CP1-3 export stopped: {error}") from None
    except psycopg.Error as error:
        detail = error.diag.message_primary if error.diag else None
        raise SystemExit(
            f"CP1-3 export stopped: database error {type(error).__name__}: {detail}"
        ) from None
    print(f"out: {result.out_dir}")
    print(f"snapshot_utc: {result.snapshot_utc.astimezone(UTC).isoformat()}")
    print(f"transaction_snapshot: {result.transaction_snapshot}")
    for name, rows in result.rows.items():
        print(f"{name}: {rows} rows")
    return 0


if __name__ == "__main__":
    sys.exit(main())
