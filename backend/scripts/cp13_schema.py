"""CP1-3 a/b export schema: the one contract between the export query and the analysis code.

Specification: docs/reviews/2026-12-14-cp1-3-read-plan.md (AGREED), sections 3 and 8 (C1-C5).
The coordinator's export query writes exactly these files; ``scripts.cp13_diagnostics`` reads
them and refuses anything else. Standard library only; never touches a database or network.

Format (every data file)
------------------------
* JSON Lines: UTF-8, one JSON object per line, each line ending in ``\\n``, no blank lines, no
  byte-order mark. The row count is the number of lines.
* Every row has exactly the listed columns (no missing and no extra key).
* Column kinds:
    - ``text``: JSON string, non-empty.
    - ``uuid``: JSON string, canonical lowercase UUID (``8-4-4-4-12``).
    - ``date``: JSON string ``YYYY-MM-DD`` (a US market session date, not a UTC instant).
    - ``timestamp``: JSON string, ISO 8601 with an explicit UTC offset (``...Z`` or ``+00:00``),
      microsecond precision allowed. Read as an aware UTC datetime.
    - ``decimal``: JSON **string** holding the database value at original precision
      (``NUMERIC::text``, or the Decimal string stored in a snapshot). A JSON number is refused.
    - ``int``: JSON integer (``true``/``false`` are refused).
    - ``bool``: JSON ``true``/``false``.
    - ``sha256``: JSON string, 64 lowercase hex characters.
    - ``sha256_list``: JSON array of ``sha256``, order preserved.
    - ``text_list``: JSON array of JSON strings, order preserved; an empty list stays empty.
    - ``object``: JSON object, written as stored (``jsonb::text``). Never re-serialized by the
      export: provider payloads and raw bar objects keep their JSON numbers exactly as stored, so
      that ``sha256(json.dumps(item, sort_keys=True, separators=(",", ":")))`` of a raw bar
      object, parsed with Python's ``json`` defaults (as psycopg reads ``jsonb``), reproduces the
      stored ``raw_content_hash`` (``ingestion/daily_bars.py``).
    - ``array``: JSON array, written as stored.
* Nullable columns may hold JSON ``null``; every other column may not.
* Sort order: rows are sorted ascending by the listed sort columns (dates and timestamps by
  value, text by code point). Where ``unique`` is set the sort key is unique.

Manifest (``manifest.json``)
----------------------------
One JSON object with exactly these keys::

    {
      "schema_version": "cp13-export-v1",
      "snapshot_utc": "<timestamp: the repeatable-read snapshot time>",
      "planned_extraction_utc": "<timestamp or null: the time recorded before the snapshot>",
      "query_commit": "<40 lowercase hex: the export query commit>",
      "files": {"<file name>": {"sha256": "<sha256 of the file bytes>", "rows": <int>}, ...}
    }

``files`` lists every file below (the read-(a) set and the read-(b) projection), each exactly
once. A run verifies the SHA-256 and row count of every file it opens before it parses any of
them, and opens no file it does not need (the (b) runner never opens E1, E2 or E6).

Files
-----
Read (a) opens E1-E6 (``e*.jsonl``). Read (b) opens only the projection (``b_*.jsonl``), which
uses the same column definitions as its source file and holds only the C5 scope: calendar
sessions through 2026-12-11 (with the pre-window history), sensor payloads of the cuts in the
window, and the window's signal-session records. The projection carries no sensor bar-version
file: read (b) works from the retained responses (C2), not from ``daily_bars``.

The (b) runner refuses (stops on) any projected row out of C5 scope: a calendar session after
2026-12-11 or fewer than 251 sessions before 2026-09-10; a session record or count row whose
signal session is outside the window; a payload whose symbol is not a sensor or differs from
its request symbol, whose request has no parseable ``end`` in the window, whose end session has
no projected evaluation, that was retrieved after the newest projected evaluation of its end
session, or whose response holds a bar stamped after 2026-12-11. A backfill or other-purpose
response of an in-scope end session is in scope and is excluded by C2, not refused.

E4, E5 and E6 have several row kinds and are split into one file per kind (listed below).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

# ============================================================== registered constants (one place)
# Read plan sections 0, 2 (P1, P4, P7, P9) and 8 (C4). Not command-line options.

WINDOW_START = date(2026, 9, 10)  # first signal session
WINDOW_END = date(2026, 12, 11)  # last signal session
OUTCOME_CUTOFF = date(2026, 12, 28)  # tenth market session after WINDOW_END (P1, C4)
WIDE_PERIOD_FROM = date(2026, 12, 2)  # wide-universe signal sessions (P7)
SECTOR_STORED_FROM = date(2026, 10, 13)  # sector stored at the signal from here (T4)
RUNNING_HIGH_ANCHOR = date(2026, 9, 9)  # P9 initial high: the 2026-09-09 close
HORIZONS = (1, 3, 5, 10)
OUTCOME_BASIS = "SIGNAL_CLOSE_MARK_TO_MARKET"
STATISTICS_FLOOR = 10  # P7
PLANNER_SESSIONS = 252  # the planner's request: 252 sessions ending at t (C2)
PRE_WINDOW_SESSIONS = PLANNER_SESSIONS - 1  # E3 starts 251 sessions before WINDOW_START
REGIME_INPUT_SESSIONS = 210
REGIME_OBSERVATIONS = 11
PRIORITY_SESSIONS = 21
SENSORS = ("SPY", "QQQ", "XLK")
MASSIVE_PROVIDER = "massive"
MASSIVE_ENDPOINT = "/v2/aggs/ticker"
BAR_ADJUSTMENT_BASIS = "split-adjusted-dividend-unadjusted"
EVALUATION_INPUT_CONFLICT = "EVALUATION_INPUT_CONFLICT_QUARANTINED"
DAILY_BAR_CONFLICT = "DAILY_BAR_CONFLICT_QUARANTINED"

SCHEMA_VERSION = "cp13-export-v1"
MANIFEST_NAME = "manifest.json"


class ExportError(ValueError):
    """The export does not meet this schema; the run stops before any table is written."""


# ===================================================================================== columns

_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_COMMIT = re.compile(r"[0-9a-f]{40}")
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _text(value: Any) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError("expected a non-empty string")
    return value


def _uuid(value: Any) -> str:
    if not isinstance(value, str) or not _UUID.fullmatch(value):
        raise ValueError("expected a canonical lowercase UUID")
    return value


def parse_date(value: Any) -> date:
    if not isinstance(value, str) or not _DATE.fullmatch(value):
        raise ValueError("expected YYYY-MM-DD")
    return date.fromisoformat(value)


def parse_timestamp(value: Any) -> datetime:
    if not isinstance(value, str) or "T" not in value:
        raise ValueError("expected an ISO 8601 timestamp")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("timestamp must carry a UTC offset")
    return parsed.astimezone(UTC)


def parse_decimal(value: Any) -> Decimal:
    if not isinstance(value, str):
        raise ValueError("expected a decimal string")
    try:
        parsed = Decimal(value)
    except InvalidOperation as error:
        raise ValueError("unparseable decimal") from error
    if not parsed.is_finite():
        raise ValueError("decimal must be finite")
    return parsed


def _int(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("expected an integer")
    return value


def _bool(value: Any) -> bool:
    if not isinstance(value, bool):
        raise ValueError("expected a boolean")
    return value


def _sha256(value: Any) -> str:
    if not isinstance(value, str) or not _SHA256.fullmatch(value):
        raise ValueError("expected 64 lowercase hex characters")
    return value


def _sha256_list(value: Any) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise ValueError("expected an array")
    return tuple(_sha256(item) for item in value)


def _text_list(value: Any) -> tuple[str, ...]:
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise ValueError("expected an array of strings")
    return tuple(value)


def _object(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError("expected an object")
    return value


def _array(value: Any) -> list[Any]:
    if not isinstance(value, list):
        raise ValueError("expected an array")
    return value


PARSERS: dict[str, Callable[[Any], Any]] = {
    "text": _text,
    "uuid": _uuid,
    "date": parse_date,
    "timestamp": parse_timestamp,
    "decimal": parse_decimal,
    "int": _int,
    "bool": _bool,
    "sha256": _sha256,
    "sha256_list": _sha256_list,
    "text_list": _text_list,
    "object": _object,
    "array": _array,
}


@dataclass(frozen=True, slots=True)
class Column:
    name: str
    kind: str
    nullable: bool = False
    note: str = ""


@dataclass(frozen=True, slots=True)
class FileSpec:
    name: str
    source: str
    rows: str
    columns: tuple[Column, ...]
    sort_key: tuple[str, ...]
    unique: bool

    @property
    def column_names(self) -> tuple[str, ...]:
        return tuple(column.name for column in self.columns)


def _c(name: str, kind: str, nullable: bool = False, note: str = "") -> Column:
    if kind not in PARSERS:
        raise AssertionError(kind)
    return Column(name, kind, nullable, note)


# Shared column sets (a projection file reuses its source file's columns).

_CALENDAR = (
    _c("session_date", "date", note="market_sessions.session_date"),
    _c("open_at", "timestamp", note="market_sessions.open_at"),
    _c("close_at", "timestamp", note="market_sessions.close_at"),
)

_SENSOR_PAYLOADS = (
    _c("payload_id", "uuid", note="raw_provider_payloads.id"),
    _c("provider", "text"),
    _c("endpoint", "text"),
    _c("content_hash", "sha256", note="raw_provider_payloads.content_hash"),
    _c("retrieved_at", "timestamp"),
    _c("symbol", "text", note="payload->'request'->>'symbol'; SPY, QQQ or XLK"),
    _c(
        "payload",
        "object",
        note="the complete stored envelope {request: {symbol, start, end, adjusted[, purpose]},"
        " response: <complete provider body>}, jsonb as stored",
    ),
)

_SENSOR_REQUEST_COUNTS = (
    _c("signal_session", "date"),
    _c("symbol", "text", note="SPY, QQQ or XLK; one row per signal session and sensor"),
    _c(
        "matching_request_payloads",
        "int",
        note="C2 item 1: retained payloads matching the planner request (provider massive,"
        " endpoint /v2/aggs/ticker, symbol, adjusted true, end = t, start = first of the 252"
        " sessions ending at t, no purpose key); explicit 0 where none",
    ),
    _c(
        "eligible_by_cut",
        "int",
        note="C2 item 2: of those, retrieved_at <= newest evaluation created_at of session t;"
        " explicit 0 where none or no evaluation",
    ),
)

_EVALUATIONS = (
    _c("signal_session", "date"),
    _c("evaluation_id", "uuid"),
    _c("instrument_id", "uuid"),
    _c("symbol", "text", note="instruments.symbol"),
    _c("strategy_id", "text", note="strategy_versions.strategy_id"),
    _c("strategy_version", "text", note="strategy_versions.version"),
    _c("parameter_hash", "text", note="strategy_versions.parameter_hash"),
    _c("code_hash", "text", note="strategy_versions.code_hash"),
    _c("status", "text", note="strategy_evaluations.status"),
    _c("created_at", "timestamp"),
    _c("candidate_present", "bool", note="decision_snapshot->'candidate' IS NOT NULL (non-null)"),
    _c("effective_regime", "text", True, note="decision_snapshot->>'effective_regime'"),
    _c(
        "regime_history",
        "array",
        True,
        note="decision_snapshot->'features'->'regime_history' as stored (11 observations)",
    ),
)

_SENSOR_EVALUATIONS = (
    _c("signal_session", "date"),
    _c("symbol", "text", note="SPY, QQQ or XLK, where the sensor has its own evaluation"),
    _c("evaluation_id", "uuid"),
    _c("created_at", "timestamp"),
    _c("bar_content_hashes", "sha256_list", note="decision_snapshot->'bar_content_hashes'"),
)

_BAR_VERSION = (
    _c("session_date", "date"),
    _c("version_kind", "text", note="'daily_bars' or 'daily_bar_revisions'"),
    _c("version_id", "text", note="row id of that table (text)"),
    _c("provider", "text"),
    _c("adjustment_basis", "text"),
    _c("quality_status", "text", True, note="daily_bars.quality_status; null for a revision"),
    _c("is_complete", "bool", True, note="daily_bars.is_complete; null for a revision"),
    _c("raw_content_hash", "sha256"),
    _c("raw_payload_id", "uuid", True),
    _c(
        "version_at",
        "timestamp",
        note="daily_bars.ingested_at or daily_bar_revisions.observed_at",
    ),
    _c("open", "decimal", note="database NUMERIC::text (may be rounded; never used for C1)"),
    _c("high", "decimal"),
    _c("low", "decimal"),
    _c("close", "decimal"),
    _c("volume", "decimal"),
)

FILES: dict[str, FileSpec] = {}


def _register(spec: FileSpec) -> None:
    if spec.name in FILES or not set(spec.sort_key) <= set(spec.column_names):
        raise AssertionError(spec.name)
    FILES[spec.name] = spec


_register(
    FileSpec(
        name="e1_candidates.jsonl",
        source="E1",
        rows="every Champion Paper evaluation with signal_session in the window and a non-null"
        " decision_snapshot->'candidate', including one with no priority block",
        columns=(
            _c("evaluation_id", "uuid"),
            _c("instrument_id", "uuid"),
            _c("symbol", "text", note="instruments.symbol"),
            _c("signal_session", "date"),
            _c("created_at", "timestamp"),
            _c("strategy_version_id", "uuid"),
            _c("strategy_id", "text"),
            _c("strategy_version", "text", note="decision_snapshot->>'strategy_version'"),
            _c("parameter_hash", "text", note="decision_snapshot->>'parameter_hash'"),
            _c("code_hash", "text", note="decision_snapshot->>'code_hash'"),
            _c("input_hash", "text"),
            _c("decision_hash", "text"),
            _c("status", "text"),
            _c(
                "priority",
                "object",
                True,
                note="features->'priority' as stored, native types: three Decimal strings,"
                " confirmation_count integer, symbol text; null when absent",
            ),
            _c("candidate_confirmation_count", "int", True, note="candidate->'confirmation_count'"),
            _c("candidate_entry_trigger", "decimal", True, note="candidate->>'entry_trigger'"),
            _c("candidate_maximum_entry", "decimal", True, note="candidate->>'maximum_entry'"),
            _c("candidate_initial_stop", "decimal", True, note="candidate->>'initial_stop'"),
            _c("bar_content_hashes", "sha256_list", note="decision_snapshot->'bar_content_hashes'"),
            _c(
                "reason_codes",
                "text_list",
                True,
                note="portfolio_selection->'reason_codes'; [] kept as []; null when no"
                " portfolio_selection block",
            ),
            _c("selection_rank", "int", True, note="portfolio_selection->'selection_rank'"),
            _c("rejection_reasons", "text_list", note="decision_snapshot->'rejection_reasons'"),
            _c("universe_version", "text", True, note="features->'universe'->>'version'"),
            _c("universe_bucket", "text", True, note="features->'universe'->>'bucket'"),
            _c("universe_tier", "text", True, note="features->'universe'->'origin'->>'tier'"),
            _c(
                "sector",
                "object",
                True,
                note="features->'universe'->'sector' as stored; null when absent",
            ),
        ),
        sort_key=("signal_session", "evaluation_id"),
        unique=True,
    )
)

_register(
    FileSpec(
        name="e2_outcomes.jsonl",
        source="E2",
        rows="every shadow_candidate_outcomes row of an E1 evaluation (no cutoff filter; the"
        " analysis ignores observed_through_session after 2026-12-28 and counts them, C4)",
        columns=(
            _c("outcome_id", "text"),
            _c("evaluation_id", "uuid"),
            _c("basis", "text"),
            _c("signal_session", "date"),
            _c("horizon_sessions", "int"),
            _c("close_return", "decimal"),
            _c("signal_close", "decimal"),
            _c("horizon_close", "decimal"),
            _c("observed_through_session", "date"),
            _c("created_at", "timestamp", note="the stored outcome time"),
            _c("source_bar_hashes", "sha256_list", True, note="where stored; else null"),
        ),
        sort_key=("evaluation_id", "horizon_sessions", "outcome_id"),
        unique=True,
    )
)

_register(
    FileSpec(
        name="e3_calendar.jsonl",
        source="E3",
        rows="every market_sessions row from 251 sessions before 2026-09-10 through 2026-12-28",
        columns=_CALENDAR,
        sort_key=("session_date",),
        unique=True,
    )
)

_register(
    FileSpec(
        name="e3_cut_times.jsonl",
        source="E3",
        rows="per signal session in the window, each cut time the system recorded",
        columns=(
            _c("signal_session", "date"),
            _c("cut_kind", "text", note="the table or marker that recorded it"),
            _c("recorded_at", "timestamp"),
        ),
        sort_key=("signal_session", "recorded_at", "cut_kind"),
        unique=True,
    )
)

_register(
    FileSpec(
        name="e4_sensor_bars.jsonl",
        source="E4",
        rows="SPY, QQQ, XLK: every stored bar version (the daily_bars row and each"
        " daily_bar_revisions row) in the E3 date range",
        columns=(_c("symbol", "text"), _c("instrument_id", "uuid"), *_BAR_VERSION),
        sort_key=("symbol", "session_date", "version_at", "version_id"),
        unique=True,
    )
)

_register(
    FileSpec(
        name="e4_sensor_payloads.jsonl",
        source="E4",
        rows="every retained raw_provider_payloads row whose request symbol is SPY, QQQ or XLK"
        " (all purposes, all times)",
        columns=_SENSOR_PAYLOADS,
        sort_key=("symbol", "retrieved_at", "payload_id"),
        unique=True,
    )
)

_register(
    FileSpec(
        name="e4_sensor_request_counts.jsonl",
        source="E4",
        rows="the two export-supplied C2 coverage counts: one row per window signal session and"
        " sensor (3 x every window session, zeros explicit)",
        columns=_SENSOR_REQUEST_COUNTS,
        sort_key=("signal_session", "symbol"),
        unique=True,
    )
)

_register(
    FileSpec(
        name="e5_expected_members.jsonl",
        source="E5",
        rows="the dated expected member set of each window signal session (no row for a session"
        " without dated evidence)",
        columns=(_c("signal_session", "date"), _c("symbol", "text")),
        sort_key=("signal_session", "symbol"),
        unique=True,
    )
)

_register(
    FileSpec(
        name="e5_evaluations.jsonl",
        source="E5",
        rows="every actual Champion Paper evaluation of each window signal session,"
        " noncandidates included",
        columns=_EVALUATIONS,
        sort_key=("signal_session", "evaluation_id"),
        unique=True,
    )
)

_register(
    FileSpec(
        name="e5_sensor_evaluations.jsonl",
        source="E5",
        rows="the ordered input hashes of any evaluated sensor (SPY, QQQ, XLK) per window session",
        columns=_SENSOR_EVALUATIONS,
        sort_key=("signal_session", "symbol", "evaluation_id"),
        unique=True,
    )
)

_register(
    FileSpec(
        name="e5_session_releases.jsonl",
        source="E5",
        rows="one row per window signal session: release identity and completeness inputs",
        columns=(
            _c("signal_session", "date"),
            _c("release_key", "text", True, note="<policy_version>:<decision_hash[:12]>"),
            _c(
                "release",
                "object",
                True,
                note="the paper_universe_releases row as an object with at least policy_version,"
                " decision_hash, complete, operational_usable, core_count, dynamic_count,"
                " target_size, selection_snapshot (input of research_population_complete)",
            ),
        ),
        sort_key=("signal_session",),
        unique=True,
    )
)

_register(
    FileSpec(
        name="e5_activation.jsonl",
        source="E5",
        rows="one row per window signal session: the activation journal state at the cut",
        columns=(
            _c("signal_session", "date"),
            _c("activation_event_id", "text", True),
            _c("operating_state", "text", True),
            _c("reason_codes", "text_list", True),
        ),
        sort_key=("signal_session",),
        unique=True,
    )
)

_register(
    FileSpec(
        name="e5_conflict_events.jsonl",
        source="E5",
        rows="every EVALUATION_INPUT_CONFLICT_QUARANTINED and DAILY_BAR_CONFLICT_QUARANTINED"
        " audit event linked to a window session (by evaluation key, or by instrument and a"
        " session among the 252 sessions ending at a window session)",
        columns=(
            _c("event_id", "text"),
            _c("action", "text"),
            _c("occurred_at", "timestamp"),
            _c("entity_id", "uuid", True, note="audit_events.entity_id (instrument)"),
            _c("evaluation_key", "text", True, note="event_data->>'evaluation_key'"),
            _c("symbol", "text", True, note="event_data->>'symbol'"),
            _c("session", "date", True, note="event_data->>'session'"),
        ),
        sort_key=("occurred_at", "event_id"),
        unique=True,
    )
)

_register(
    FileSpec(
        name="e6_candidate_bars.jsonl",
        source="E6",
        rows="for each E1 candidate, the 21 sessions ending at its signal session: every stored"
        " version, with the matched raw bar object from its retained payload",
        columns=(
            _c("evaluation_id", "uuid"),
            *_BAR_VERSION,
            _c(
                "raw_bar",
                "object",
                True,
                note="the item of the version's retained payload response.results whose"
                " canonical sha256 equals raw_content_hash, as stored; null when none",
            ),
            _c("payload_retrieved_at", "timestamp", True, note="that payload's retrieved_at"),
        ),
        sort_key=("evaluation_id", "session_date", "version_at", "version_id"),
        unique=True,
    )
)

_register(
    FileSpec(
        name="e6_forward_bars.jsonl",
        source="E6",
        rows="for each E1 candidate, each of the ten sessions after its signal session that is on"
        " or before 2026-12-28: whether a valid complete daily_bars row exists (no price)",
        columns=(
            _c("evaluation_id", "uuid"),
            _c("forward_index", "int", note="1 to 10"),
            _c("session_date", "date"),
            _c("valid_complete_bar", "bool"),
        ),
        sort_key=("evaluation_id", "forward_index"),
        unique=True,
    )
)

_register(
    FileSpec(
        name="e6_membership.jsonl",
        source="E6",
        rows="for each E1 candidate, dated membership evidence for each forward session of"
        " e6_forward_bars (null where no dated evidence)",
        columns=(
            _c("evaluation_id", "uuid"),
            _c("session_date", "date"),
            _c("is_member", "bool", True),
        ),
        sort_key=("evaluation_id", "session_date"),
        unique=True,
    )
)

# Read-(b) projection (C5): same columns as the source file, C5 scope only.
for _name, _source, _rows, _columns, _sort in (
    (
        "b_e3_calendar.jsonl",
        "E3 projection",
        "market_sessions from 251 sessions before 2026-09-10 through 2026-12-11 only",
        _CALENDAR,
        ("session_date",),
    ),
    (
        "b_e4_sensor_payloads.jsonl",
        "E4 projection",
        "SPY, QQQ, XLK payloads with request end in the window, retrieved no later than the"
        " newest evaluation of their end session; no later response",
        _SENSOR_PAYLOADS,
        ("symbol", "retrieved_at", "payload_id"),
    ),
    (
        "b_e4_sensor_request_counts.jsonl",
        "E4 projection",
        "identical to e4_sensor_request_counts.jsonl",
        _SENSOR_REQUEST_COUNTS,
        ("signal_session", "symbol"),
    ),
    (
        "b_e5_evaluations.jsonl",
        "E5 projection",
        "identical to e5_evaluations.jsonl (window sessions only)",
        _EVALUATIONS,
        ("signal_session", "evaluation_id"),
    ),
    (
        "b_e5_sensor_evaluations.jsonl",
        "E5 projection",
        "identical to e5_sensor_evaluations.jsonl (window sessions only)",
        _SENSOR_EVALUATIONS,
        ("signal_session", "symbol", "evaluation_id"),
    ),
):
    _register(FileSpec(_name, _source, _rows, _columns, _sort, True))

READ_A_FILES = tuple(name for name in FILES if name.startswith("e"))
READ_B_FILES = tuple(name for name in FILES if name.startswith("b_"))


# ================================================================================= loading

Row = dict[str, Any]


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def load_manifest(export_dir: Path) -> dict[str, Any]:
    path = export_dir / MANIFEST_NAME
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as error:
        raise ExportError(f"{MANIFEST_NAME}: unreadable ({error})") from error
    expected = {"schema_version", "snapshot_utc", "planned_extraction_utc", "query_commit", "files"}
    if not isinstance(manifest, dict) or set(manifest) != expected:
        raise ExportError(f"{MANIFEST_NAME}: keys must be exactly {sorted(expected)}")
    if manifest["schema_version"] != SCHEMA_VERSION:
        raise ExportError(f"{MANIFEST_NAME}: schema_version must be {SCHEMA_VERSION}")
    try:
        snapshot = parse_timestamp(manifest["snapshot_utc"])
        planned = (
            None
            if manifest["planned_extraction_utc"] is None
            else parse_timestamp(manifest["planned_extraction_utc"])
        )
    except ValueError as error:
        raise ExportError(f"{MANIFEST_NAME}: {error}") from error
    commit = manifest["query_commit"]
    if not isinstance(commit, str) or not _COMMIT.fullmatch(commit):
        raise ExportError(f"{MANIFEST_NAME}: query_commit must be 40 lowercase hex")
    files = manifest["files"]
    if not isinstance(files, dict) or set(files) != set(FILES):
        raise ExportError(f"{MANIFEST_NAME}: files must list exactly {sorted(FILES)}")
    for name, entry in files.items():
        if (
            not isinstance(entry, dict)
            or set(entry) != {"sha256", "rows"}
            or not isinstance(entry["sha256"], str)
            or not _SHA256.fullmatch(entry["sha256"])
            or isinstance(entry["rows"], bool)
            or not isinstance(entry["rows"], int)
            or entry["rows"] < 0
        ):
            raise ExportError(f"{MANIFEST_NAME}: entry for {name} must be {{sha256, rows}}")
    return {
        "schema_version": SCHEMA_VERSION,
        "snapshot_utc": snapshot,
        "planned_extraction_utc": planned,
        "query_commit": commit,
        "files": {name: dict(entry) for name, entry in sorted(files.items())},
    }


def _read_lines(path: Path, spec: FileSpec) -> list[bytes]:
    data = path.read_bytes()
    if not data:
        return []
    if data.startswith(b"\xef\xbb\xbf") or not data.endswith(b"\n"):
        raise ExportError(f"{spec.name}: must be BOM-free and end every line with a newline")
    lines = data[:-1].split(b"\n")
    if any(not line.strip() for line in lines):
        raise ExportError(f"{spec.name}: blank line")
    return lines


def parse_rows(spec: FileSpec, lines: Sequence[bytes]) -> list[Row]:
    rows: list[Row] = []
    names = set(spec.column_names)
    for number, line in enumerate(lines, start=1):
        try:
            raw = json.loads(line.decode("utf-8"))
        except (UnicodeError, ValueError) as error:
            raise ExportError(f"{spec.name} line {number}: not JSON ({error})") from error
        if not isinstance(raw, dict):
            raise ExportError(f"{spec.name} line {number}: not a JSON object")
        if set(raw) != names:
            missing = sorted(names - set(raw))
            extra = sorted(set(raw) - names)
            raise ExportError(
                f"{spec.name} line {number}: missing columns {missing}, unknown columns {extra}"
            )
        row: Row = {}
        for column in spec.columns:
            value = raw[column.name]
            if value is None:
                if not column.nullable:
                    raise ExportError(f"{spec.name} line {number}: {column.name} is null")
                row[column.name] = None
                continue
            try:
                row[column.name] = PARSERS[column.kind](value)
            except ValueError as error:
                raise ExportError(
                    f"{spec.name} line {number}: {column.name}: {error}"
                ) from error
        rows.append(row)
    keys = [tuple(row[name] for name in spec.sort_key) for row in rows]
    for index in range(1, len(keys)):
        if keys[index] < keys[index - 1] or (spec.unique and keys[index] == keys[index - 1]):
            raise ExportError(
                f"{spec.name} line {index + 1}: rows not sorted by {spec.sort_key}"
                + (" (unique)" if spec.unique else "")
            )
    return rows


def load_export(
    export_dir: Path, names: Sequence[str]
) -> tuple[dict[str, Any], dict[str, list[Row]]]:
    """Verify the manifest hash and row count of every named file, then parse and validate.

    Nothing is parsed until every named file's bytes match the manifest. Files not named are
    never opened.
    """
    manifest = load_manifest(export_dir)
    raw: dict[str, list[bytes]] = {}
    for name in names:
        spec = FILES[name]
        path = export_dir / name
        if not path.is_file():
            raise ExportError(f"{name}: missing")
        entry = manifest["files"][name]
        if sha256_file(path) != entry["sha256"]:
            raise ExportError(f"{name}: SHA-256 does not match the manifest")
        lines = _read_lines(path, spec)
        if len(lines) != entry["rows"]:
            raise ExportError(f"{name}: row count {len(lines)} != manifest {entry['rows']}")
        raw[name] = lines
    return manifest, {name: parse_rows(FILES[name], raw[name]) for name in names}


def describe() -> list[Mapping[str, Any]]:
    """The schema as data (for the export query author and the result file)."""
    return [
        {
            "file": spec.name,
            "source": spec.source,
            "rows": spec.rows,
            "sort_key": list(spec.sort_key),
            "unique": spec.unique,
            "columns": [
                {"name": c.name, "kind": c.kind, "nullable": c.nullable, "note": c.note}
                for c in spec.columns
            ],
        }
        for spec in FILES.values()
    ]
