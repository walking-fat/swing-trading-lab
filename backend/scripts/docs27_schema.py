"""docs/27 stop-distance learning study: export contract ``docs27-export-v1``.

The one contract between the coordinator's (not yet written) docs/27 export query and
``scripts.docs27_analysis``. The analysis refuses anything else. Standard library only (plus the
column parsers and ``FileSpec`` pattern of ``scripts.cp13_schema``, reused so the export tooling
keeps one style); never touches a database or network.

Specification
-------------
* ``docs/27-stop-distance-learning-study.md`` sections 1, 2, 3.1, 3.3, 3.5, 4, 4.1 and 5.
* ``docs/reviews/2026-12-14-w47-kill-record-design.md``: the appendix (starting schema and the
  docs/27 additions, GPT's text in 12.3 replacing 11.3), B-2 (cut marker), B-3/F3 (the study
  completeness path), B-4 (outcome states), 13.3 item 3 and 14.1 items 3 and 6.

Columns marked **"defined by W-47 Part B, names proposed here"** come from Part B tables or from
``S/research_completeness.py`` (``STUDY_SESSION_COMPLETENESS_SQL``), neither of which exists at
this commit. Their names and meanings are this module's proposal; the Part B build either
produces them as written or changes this module (and its tests) before any export exists.

Format (every data file)
------------------------
Exactly the ``scripts.cp13_schema`` format: JSON Lines, UTF-8, one object per line, every line
ending in ``\\n``, no BOM, no blank line; every row has exactly the listed columns; the same
column kinds (``text``, ``uuid``, ``date``, ``timestamp``, ``decimal`` as a JSON *string*,
``int``, ``bool``, ``sha256``, ``sha256_list``, ``text_list``, ``object``, ``array``); nullable
columns only may hold ``null``; rows sorted ascending by the sort key, which is unique where
``unique`` is set (a repeated key is a duplicate row and stops the run). Enumerated text
columns (``ENUMS``) must hold one of the listed values.

Manifest (``manifest.json``)
----------------------------
One JSON object with exactly these keys::

    {
      "schema_version": "docs27-export-v1",
      "snapshot_utc": "<timestamp: the repeatable-read snapshot time>",
      "planned_extraction_utc": "<timestamp or null>",
      "query_commit": "<40 lowercase hex: the export query commit>",
      "data_cut": {
        "cut_id": "<text: the predeclared data cut's identifier>",
        "cut_session": "<date: the last completed market session the export covers>",
        "terminal": <bool: true only for the registered terminal cut (docs/27 section 3.1)>
      },
      "files": {"<file name>": {"sha256": "<sha256 of the bytes>", "rows": <int>}, ...}
    }

``files`` lists every file below exactly once. Every file's SHA-256 and row count is verified
before any file is parsed.

Registration (``--registration``, not part of the export)
---------------------------------------------------------
The pins of docs/27 section 4.2 are an input to the analysis, never module constants (they are
"pending registration" at this commit). See ``REGISTRATION_KEYS`` and
``scripts.docs27_analysis.load_registration``. A pin holding ``"pending registration"`` is
refused.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from scripts.cp13_schema import (
    PARSERS,
    Column,
    FileSpec,
    parse_date,
    parse_timestamp,
    sha256_file,
)

SCHEMA_VERSION = "docs27-export-v1"
MANIFEST_NAME = "manifest.json"
REGISTRATION_VERSION = "docs27-registration-v1"
PENDING = "pending registration"

# Registered design constants of docs/27 (section 1 items 3, 5, 6, 8, 9; section 2; 3.1 (c)).
# These are the agreed design, not registration pins; a change is a new registration.
WINDOW_SESSIONS = 126
MATURITY_SESSIONS = 10
PRIMARY_HORIZON = 10
OTHER_HORIZONS = (1, 3, 5)  # section 2; the 20-session horizon is never used (S8)
HORIZONS = (1, 3, 5, 10)
MIN_CANDIDATES = 6
MIN_USABLE_SESSIONS = 40
BLOCK_LENGTH = 21
RESAMPLES = 10_000
SEED = 61022026
OUTCOME_BASIS = "SIGNAL_CLOSE_MARK_TO_MARKET"
ELIGIBLE_STATUSES = ("ACCEPTED", "CAPACITY_SKIPPED", "ENTRY_AUTHORITY_DISABLED")
REJECTED = "REJECTED"
QUARANTINED = "QUARANTINED"

OPERATING_STATES = ("ACTIVE", "TIMED_PAUSE", "IDLE_AFTER_KILL", "OTHER_FREEZE", "UNKNOWN")
OUTCOME_STATE_VALUES = ("MATURED", "UNAVAILABLE")
UNAVAILABLE_REASONS = (
    "SPLIT_IN_WINDOW",
    "ADJUSTMENT_BASIS_UNVERIFIED",
    "SPLIT_COVERAGE_FAILED",
    "SPLIT_COVERAGE_INCOMPLETE",
    "MISSING_HORIZON_BAR",
)
PLAN_STATES = (
    "NOT_PUBLISHED",
    "PUBLISHED_UNFILLED",
    "FILLED_OPEN",
    "FILLED_CLOSED",
    "UNRESOLVED",
    "UNAVAILABLE",
)
RELEASE_SOURCES = ("paper_universe_releases", "paper_research_universe_evidence")
CUT_MODES = ("PUBLICATION", "EVALUATION_ONLY")

PART_B = "defined by W-47 Part B, names proposed here"


class ExportError(ValueError):
    """The export (or registration) does not meet this contract: stop before any output."""


def _c(name: str, kind: str, nullable: bool = False, note: str = "") -> Column:
    if kind not in PARSERS:
        raise AssertionError(kind)
    return Column(name, kind, nullable, note)


FILES: dict[str, FileSpec] = {}


def _register(spec: FileSpec) -> None:
    if spec.name in FILES or not set(spec.sort_key) <= set(spec.column_names):
        raise AssertionError(spec.name)
    FILES[spec.name] = spec


_register(
    FileSpec(
        name="calendar.jsonl",
        source="market_sessions",
        rows="every scheduled market session from the registered first signal session through"
        " the later of the data cut session and the tenth session after the 126th signal"
        " session (where market_sessions holds it): the first 126 rows carry positions 1..126"
        " (the fixed study calendar, docs/27 section 1 item 8), later rows position null",
        columns=(
            _c("session_date", "date", note="market_sessions.session_date (exchange-local date)"),
            _c("position", "int", True, note="1..126 for the window's signal sessions; else null"),
        ),
        sort_key=("session_date",),
        unique=True,
    )
)

_register(
    FileSpec(
        name="sessions.jsonl",
        source="activation journal, evaluation-cut marker, S/research_completeness.py",
        rows="one row per window signal session on or before the data cut session, whatever its"
        " state (no session is ever left out: a session with no release has a row too)",
        columns=(
            _c("signal_session", "date"),
            _c("position", "int", note="1..126, equal to calendar.jsonl"),
            _c(
                "operating_state",
                "text",
                note="ACTIVE, TIMED_PAUSE, IDLE_AFTER_KILL, OTHER_FREEZE or UNKNOWN, from the"
                " latest paper_strategy_activation_events row at the cut (W-47 appendix,"
                " 'Operating state ...'; 11.3 as replaced in 12.3). Mapping of activation"
                " reason codes to these states: " + PART_B,
            ),
            _c("activation_event_id", "text", True, note="that activation row's id"),
            _c("activation_reason_codes", "text_list", True, note="that row's reason codes"),
            _c("cut_mode", "text", True, note="evaluation-cut marker mode (Q11); " + PART_B),
            _c(
                "deployed_revision_at_signal",
                "text",
                True,
                note="planner deployed revision on the immutable evaluation-cut marker (13.3"
                " item 3, 14.1 item 6); null when no marker, and the session is then"
                " unavailable (CUT_MARKER_MISSING; docs/27 sections 4 and 4.1); " + PART_B,
            ),
            _c(
                "cut_provenance_demonstrated",
                "bool",
                True,
                note="false when a partly completed cut spans two deployments and its"
                " provenance is not demonstrable under docs/27 4.1 (14.1 item 6): the session is"
                " then unavailable; anything but true (false or null) makes the session"
                " unavailable; " + PART_B,
            ),
            _c(
                "release_source",
                "text",
                True,
                note="the one release chosen from the union of the two release tables; null"
                " when the session has no release; " + PART_B,
            ),
            _c("release_policy_version", "text", True, note="the release's policy_version"),
            _c("release_decision_hash", "sha256", True, note="the release's full decision_hash"),
            _c(
                "release_dual_source_conflict",
                "bool",
                note="both tables hold a release for the session with different membership or"
                " decision hash (B-3, Q8); " + PART_B,
            ),
            _c(
                "release_decision_hash_verified",
                "bool",
                note="full decision_hash checked against the stored snapshot; " + PART_B,
            ),
            _c(
                "release_membership_verified",
                "bool",
                note="core plus dynamic membership, no duplicates; " + PART_B,
            ),
            _c(
                "research_population_complete",
                "bool",
                note="S/paper_universe_coverage.py research_population_complete(release);"
                " false when no release",
            ),
            _c("required_member_count", "int", note="members the module requires; 0 if none"),
            _c(
                "quarantined_member_count",
                "int",
                note="required members whose evaluation is quarantined (audit-event evidence;"
                " quarantine leaves no evaluation row, read plan section 1 item 3); " + PART_B,
            ),
            _c(
                "study_session_complete",
                "bool",
                note="the module's overall verdict for the session (F3); " + PART_B,
            ),
            _c(
                "completeness_failures",
                "text_list",
                note="the module's failing check codes, sorted; [] when complete; " + PART_B,
            ),
            _c(
                "completeness_module_blob",
                "text",
                True,
                note="git blob of S/research_completeness.py used by the export; " + PART_B,
            ),
        ),
        sort_key=("signal_session",),
        unique=True,
    )
)

_register(
    FileSpec(
        name="members.jsonl",
        source="the session's release (either table)",
        rows="every member of each session's dated release (core plus dynamic); no row for a"
        " session without a release",
        columns=(
            _c("signal_session", "date"),
            _c("symbol", "text"),
            _c("bucket", "text", note="core or dynamic, as released"),
            _c("tier", "text", True, note="origin tier where the release records one"),
        ),
        sort_key=("signal_session", "symbol"),
        unique=True,
    )
)

_register(
    FileSpec(
        name="evaluations.jsonl",
        source="strategy_evaluations (Champion Paper, any identity), decision_snapshot",
        rows="every Champion Paper evaluation of each window session on or before the cut, under"
        " any strategy identity, candidates and noncandidates alike (completeness evidence,"
        " 12.3)",
        columns=(
            _c("evaluation_id", "uuid"),
            _c("signal_session", "date", note="E.signal_session"),
            _c("instrument_id", "uuid"),
            _c("symbol", "text", note="instruments.symbol"),
            _c("created_at", "timestamp"),
            _c("strategy_id", "text", note="decision_snapshot->>'strategy_id'"),
            _c("strategy_version", "text", note="decision_snapshot->>'strategy_version'"),
            _c("parameter_hash", "text", note="decision_snapshot->>'parameter_hash'"),
            _c("code_hash", "text", note="decision_snapshot->>'code_hash'"),
            _c(
                "status",
                "text",
                note="E.status: ACCEPTED, CAPACITY_SKIPPED, ENTRY_AUTHORITY_DISABLED (Part B),"
                " REJECTED or QUARANTINED",
            ),
            _c("candidate_present", "bool", note="decision_snapshot->'candidate' is non-null"),
            _c("entry_trigger", "decimal", True, note="candidate->>'entry_trigger'"),
            _c("initial_stop", "decimal", True, note="candidate->>'initial_stop'"),
            _c(
                "maximum_entry",
                "decimal",
                True,
                note="candidate->>'maximum_entry' (carried for audit only; never used for the"
                " study's distance)",
            ),
            _c("pullback_low", "decimal", True, note="candidate->>'pullback_low'"),
            _c("atr14", "decimal", True, note="candidate->>'atr14'"),
            _c(
                "signal_close",
                "decimal",
                True,
                note="daily_bars.close of the evaluation's signal-session bar (provider massive,"
                " split-adjusted-dividend-unadjusted, VALID, complete): the bar whose"
                " raw_content_hash is the last element of decision_snapshot->'bar_content_hashes';"
                " null when that bar cannot be matched",
            ),
            _c(
                "priority",
                "object",
                True,
                note="features->'priority' as stored (excess_return_vs_qqq_20,"
                " stop_distance_fraction, ...); null when absent. Its stop_distance_fraction is"
                " never used",
            ),
            _c("universe_version", "text", True, note="features->'universe'->>'version'"),
            _c("universe_bucket", "text", True, note="features->'universe'->>'bucket'"),
            _c(
                "universe_origin",
                "object",
                True,
                note="features->'universe'->'origin' as stored (tier, tier_policy_version,"
                " universe_policy_version, universe_decision_hash); null when absent",
            ),
            _c("sector", "object", True, note="features->'universe'->'sector' as stored"),
            _c(
                "candidate_exclusion",
                "object",
                True,
                note="features->'candidate_exclusion' as stored; present only on excluded"
                " symbols (champion_daily.py)",
            ),
            _c("selected", "bool", True, note="portfolio_selection->'selected'"),
            _c("selection_rank", "int", True, note="portfolio_selection->'selection_rank'"),
            _c("reason_codes", "text_list", True, note="portfolio_selection->'reason_codes'"),
            _c("rejection_reasons", "text_list", note="decision_snapshot->'rejection_reasons'"),
        ),
        sort_key=("signal_session", "evaluation_id"),
        unique=True,
    )
)

_register(
    FileSpec(
        name="outcomes.jsonl",
        source="shadow_candidate_outcomes",
        rows="every stored outcome row (horizons 1, 3, 5, 10) of an evaluations.jsonl row",
        columns=(
            _c("outcome_id", "text"),
            _c("evaluation_id", "uuid"),
            _c("horizon_sessions", "int"),
            _c("basis", "text"),
            _c("signal_session", "date"),
            _c("observed_through_session", "date"),
            _c("signal_close", "decimal"),
            _c("horizon_close", "decimal"),
            _c("close_return", "decimal"),
            _c("created_at", "timestamp"),
            _c("source_bar_hashes", "sha256_list", True),
        ),
        sort_key=("evaluation_id", "horizon_sessions"),
        unique=True,
    )
)

_register(
    FileSpec(
        name="outcome_states.jsonl",
        source="shadow_candidate_outcome_states (B-4)",
        rows="every terminal state row of an evaluations.jsonl row; " + PART_B,
        columns=(
            _c("evaluation_id", "uuid"),
            _c("horizon_sessions", "int"),
            _c("state", "text", note="MATURED or UNAVAILABLE"),
            _c("reason", "text", True, note="UNAVAILABLE reason (B-4); null when MATURED"),
            _c(
                "adjustment_basis",
                "text",
                True,
                note="bar adjustment basis the state was verified on. MATURED: required and"
                " equal to the registered pin, else the observation is INVALID (null or wrong)."
                " UNAVAILABLE: may be null (basis unverified or absent); the stored reason is"
                " kept whatever this value is",
            ),
            _c("split_lookup_id", "text", True),
            _c("split_coverage_through", "date", True),
            _c("close_revision_count", "int", True),
            _c("evidence_cutoff", "timestamp", True),
            _c(
                "deployed_revision_at_materialisation",
                "text",
                True,
                note="deployed revision when the state was written (13.3 item 3)",
            ),
            _c("recorded_at", "timestamp"),
        ),
        sort_key=("evaluation_id", "horizon_sessions"),
        unique=True,
    )
)

_register(
    FileSpec(
        name="qqq_closes.jsonl",
        source="daily_bars (QQQ, massive, split-adjusted-dividend-unadjusted, VALID, complete)",
        rows="one row per calendar.jsonl session; close null where no such bar is stored",
        columns=(
            _c("session_date", "date"),
            _c("close", "decimal", True),
            _c("raw_content_hash", "sha256", True),
            _c("first_stored_at", "timestamp", True, note="daily_bars.ingested_at"),
        ),
        sort_key=("session_date",),
        unique=True,
    )
)

_register(
    FileSpec(
        name="plans.jsonl",
        source="trade_plans and the Paper lifecycle; plan-state mapping " + PART_B,
        rows="one row per evaluations.jsonl row with candidate_present true",
        columns=(
            _c("evaluation_id", "uuid"),
            _c(
                "plan_state",
                "text",
                note="NOT_PUBLISHED, PUBLISHED_UNFILLED, FILLED_OPEN, FILLED_CLOSED, UNRESOLVED"
                " or UNAVAILABLE at the data cut",
            ),
            _c("plan_id", "text", True),
            _c(
                "realized_r",
                "decimal",
                True,
                note="FILLED_CLOSED only, null when not computable; never zero-filled",
            ),
        ),
        sort_key=("evaluation_id",),
        unique=True,
    )
)

ENUMS: dict[tuple[str, str], tuple[str, ...]] = {
    ("sessions.jsonl", "operating_state"): OPERATING_STATES,
    ("sessions.jsonl", "cut_mode"): CUT_MODES,
    ("sessions.jsonl", "release_source"): RELEASE_SOURCES,
    ("outcome_states.jsonl", "state"): OUTCOME_STATE_VALUES,
    ("outcome_states.jsonl", "reason"): UNAVAILABLE_REASONS,
    ("plans.jsonl", "plan_state"): PLAN_STATES,
}

# Files a coverage-only run opens (docs/27 section 5): no QQQ prices, no plans.
COVERAGE_FILES = (
    "calendar.jsonl",
    "sessions.jsonl",
    "members.jsonl",
    "evaluations.jsonl",
    "outcomes.jsonl",
    "outcome_states.jsonl",
)
ALL_FILES = tuple(FILES)

REGISTRATION_KEYS = {
    "registration_version": "docs27-registration-v1",
    "registration_commit": "40 lowercase hex: the signed registration commit",
    "strategy_id": "text pin (4.2)",
    "strategy_version": "text pin",
    "parameter_hash": "text pin",
    "code_hash": "text pin",
    "universe_policy_version": "text pin: the release policy_version every session must carry",
    "origin_tier_policy_version": "text pin, or null where the policy records no origin",
    "candidate_exclusion": "{policy_version, reason_code, effective_signal_session (date),"
    " excluded_symbols (sorted text list)}",
    "adjustment_basis": "text pin: the bar basis of a valid outcome",
    "window_first_signal_session": "date: position 1 of the fixed calendar",
    "terminal_data_cut": "{cut_id, cut_session (date)} or null before it is declared",
}


Row = dict[str, Any]


def load_manifest(export_dir: Path) -> dict[str, Any]:
    path = export_dir / MANIFEST_NAME
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as error:
        raise ExportError(f"{MANIFEST_NAME}: unreadable ({error})") from error
    expected = {
        "schema_version",
        "snapshot_utc",
        "planned_extraction_utc",
        "query_commit",
        "data_cut",
        "files",
    }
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
    if not _is_commit(commit):
        raise ExportError(f"{MANIFEST_NAME}: query_commit must be 40 lowercase hex")
    cut = manifest["data_cut"]
    if (
        not isinstance(cut, dict)
        or set(cut) != {"cut_id", "cut_session", "terminal"}
        or not isinstance(cut["cut_id"], str)
        or not cut["cut_id"]
        or not isinstance(cut["terminal"], bool)
    ):
        raise ExportError(f"{MANIFEST_NAME}: data_cut must be {{cut_id, cut_session, terminal}}")
    try:
        cut_session = parse_date(cut["cut_session"])
    except ValueError as error:
        raise ExportError(f"{MANIFEST_NAME}: data_cut.cut_session: {error}") from error
    files = manifest["files"]
    if not isinstance(files, dict) or set(files) != set(FILES):
        raise ExportError(f"{MANIFEST_NAME}: files must list exactly {sorted(FILES)}")
    for name, entry in files.items():
        if (
            not isinstance(entry, dict)
            or set(entry) != {"sha256", "rows"}
            or not isinstance(entry["sha256"], str)
            or len(entry["sha256"]) != 64
            or any(ch not in "0123456789abcdef" for ch in entry["sha256"])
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
        "data_cut": {
            "cut_id": cut["cut_id"],
            "cut_session": cut_session,
            "terminal": cut["terminal"],
        },
        "files": {name: dict(entry) for name, entry in sorted(files.items())},
    }


def _is_commit(value: Any) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 40
        and all(ch in "0123456789abcdef" for ch in value)
    )


def _read_lines(path: Path, name: str) -> list[bytes]:
    data = path.read_bytes()
    if not data:
        return []
    if data.startswith(b"\xef\xbb\xbf") or not data.endswith(b"\n"):
        raise ExportError(f"{name}: must be BOM-free and end every line with a newline")
    lines = data[:-1].split(b"\n")
    if any(not line.strip() for line in lines):
        raise ExportError(f"{name}: blank line")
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
                raise ExportError(f"{spec.name} line {number}: {column.name}: {error}") from error
            allowed = ENUMS.get((spec.name, column.name))
            if allowed is not None and row[column.name] not in allowed:
                raise ExportError(
                    f"{spec.name} line {number}: {column.name} must be one of {list(allowed)}"
                )
        rows.append(row)
    keys = [tuple(row[name] for name in spec.sort_key) for row in rows]
    for index in range(1, len(keys)):
        if keys[index] < keys[index - 1] or (spec.unique and keys[index] == keys[index - 1]):
            raise ExportError(
                f"{spec.name} line {index + 1}: rows not sorted by {spec.sort_key}"
                + (" (duplicate key)" if keys[index] == keys[index - 1] else "")
            )
    return rows


def load_export(
    export_dir: Path, names: Sequence[str]
) -> tuple[dict[str, Any], dict[str, list[Row]]]:
    """Verify every named file's SHA-256 and row count, then parse and validate them all.

    Nothing is parsed until every named file's bytes match the manifest; unnamed files are
    never opened.
    """
    manifest = load_manifest(export_dir)
    raw: dict[str, list[bytes]] = {}
    for name in names:
        path = export_dir / name
        if not path.is_file():
            raise ExportError(f"{name}: missing")
        entry = manifest["files"][name]
        if sha256_file(path) != entry["sha256"]:
            raise ExportError(f"{name}: SHA-256 does not match the manifest")
        lines = _read_lines(path, name)
        if len(lines) != entry["rows"]:
            raise ExportError(f"{name}: row count {len(lines)} != manifest {entry['rows']}")
        raw[name] = lines
    return manifest, {name: parse_rows(FILES[name], raw[name]) for name in names}


def describe() -> list[Mapping[str, Any]]:
    """The contract as data (for the export query author and the result provenance)."""
    return [
        {
            "file": spec.name,
            "source": spec.source,
            "rows": spec.rows,
            "sort_key": list(spec.sort_key),
            "unique": spec.unique,
            "columns": [
                {
                    "name": c.name,
                    "kind": c.kind,
                    "nullable": c.nullable,
                    "enum": list(ENUMS.get((spec.name, c.name), ())),
                    "note": c.note,
                }
                for c in spec.columns
            ],
        }
        for spec in FILES.values()
    ]
