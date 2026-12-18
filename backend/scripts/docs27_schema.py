"""docs/27 stop-distance learning study: export contract ``docs27-export-v3``.

The one contract between the coordinator's (not yet written) docs/27 export query and
``scripts.docs27_analysis``. The analysis refuses anything else. Standard library only (plus the
column parsers and ``FileSpec`` pattern of ``scripts.cp13_schema``, reused so the export tooling
keeps one style); never touches a database or network.

Specification
-------------
* ``docs/27-stop-distance-learning-study.md`` sections 1, 2, 3.1, 3.3, 3.5, 4, 4.1 and 5.
* ``docs/reviews/2026-12-14-w47-kill-record-design.md``: the appendix (starting schema and the
  docs/27 additions, GPT's text in 12.3 replacing 11.3), B-2 (cut marker), B-3/F3 (the study
  completeness path), B-4 (outcome states), 12.3 F4/F5, 13.3 item 3 and 14.1 items 3, 4 and 6.
* ``docs/reviews/2026-12-15-docs27-analysis-build.md`` section 6 (GPT implementation review
  round 1: B1 to B4 and the nonblocking notes). v2 changes against v1: the manifest's
  ``export_query_blob`` and ``data_cut.completion`` (B1, B2); ``calendar.jsonl`` ``close_at``
  and interim prefixes (B1, nonblocking); ``sessions.jsonl`` ``completeness_module_blob``
  non-null (B2); ``evaluations.jsonl`` ``signal_close`` redefined and ``signal_bar_hash`` added
  (nonblocking, B3); ``outcomes.jsonl`` ``source_bar_hashes`` non-null (B3); the new metadata
  projection ``outcome_meta.jsonl`` (B4); the ``outcome_states.jsonl`` verification columns
  (B3); the manifest may omit the return-bearing files (B4).
* GPT implementation review round 2 (B3 chronology; Part B rulings P3 and P5). v3 changes
  against v2: ``outcome_states.jsonl`` gains ``split_coverage_scope`` (P3: an explicit
  ``FULL_SYMBOL_HISTORY`` scope meets the start-of-coverage requirement of an unfiltered
  lookup) and ``signal_bar_lineage_hashes`` (P5: the signal bar's original hash and its recorded
  revisions); a MATURED state recorded, or an outcome created, before the New York date on
  which one of its source bars was first stored is INVALID (B3 chronology, enforced in
  ``scripts.docs27_analysis.observe``).
* W-47 Part B build (design note section 19.9.4): the field notes of ``sessions.jsonl``
  ``release_source`` and ``release_dual_source_conflict`` scope release selection and the
  conflict to the study's registered source identity. The contract id stays
  ``docs27-export-v3``; no column, kind or nullability changes.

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
      "schema_version": "docs27-export-v3",
      "snapshot_utc": "<timestamp: the repeatable-read snapshot time>",
      "planned_extraction_utc": "<timestamp or null>",
      "query_commit": "<40 lowercase hex: the export query commit>",
      "export_query_blob": "<40 lowercase hex: git blob of the export query file that ran>",
      "data_cut": {
        "cut_id": "<text: the predeclared data cut's identifier>",
        "cut_session": "<date: the last completed market session the export covers>",
        "terminal": <bool: true only for the registered terminal cut (docs/27 section 3.1)>,
        "completion": null or {
          "criterion": "<text: the cut-completion criterion identifier>",
          "maturation_completed_utc": "<timestamp: when the predeclared maturation step for
                                        the cut session completed>"
        }
      },
      "files": {"<file name>": {"sha256": "<sha256 of the bytes>", "rows": <int>}, ...}
    }

``data_cut.completion`` is the cut-completion evidence (B1). The terminal read requires it,
requires ``criterion`` to equal the registration's ``cut_completion_criterion`` (frozen at
registration) and requires ``close_at(cut_session) <= maturation_completed_utc <=
snapshot_utc``, all checked before any return-bearing file is opened. Missing outcomes never
delay the cut (docs/27 3.1). How the maturation step records its completion time: defined by
W-47 Part B, names proposed here.

``files`` lists every ``COVERAGE_FILES`` file and may list any other file below, each once. A
read verifies the SHA-256 and row count of exactly the files it opens, before parsing any of
them, and never opens, hashes or parses another file. An interim export may omit the
return-bearing files (``RETURN_BEARING_FILES``); the terminal export lists every file.

Return-bearing files and the metadata projection (B4)
-----------------------------------------------------
``outcomes.jsonl`` (closes and returns), ``qqq_closes.jsonl`` (QQQ prices) and ``plans.jsonl``
(realized R) are return-bearing. Coverage-only mode never opens them; it reads the metadata
projection ``outcome_meta.jsonl`` (no price, return or R), which the terminal read cross-checks
row for row against ``outcomes.jsonl`` (any disagreement is a data fault).

``evaluations.jsonl`` carries signal-time values only: the stored candidate prices, ATR14, the
stored latest close and the stored backward-looking 20-session excess return, all fixed at the
signal cut. It holds no forward price, forward return, outcome or realized R, so it is not
return-bearing. Coverage mode reads it for grouping (``entry_trigger``, ``initial_stop``,
``symbol``) and for the identity, universe, exclusion and status checks; it never reads
``maximum_entry``, ``pullback_low``, ``atr14``, ``signal_close``, ``priority`` or ``sector``.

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

SCHEMA_VERSION = "docs27-export-v3"
MANIFEST_NAME = "manifest.json"
REGISTRATION_VERSION = "docs27-registration-v3"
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
# P3: the one explicit split-lookup coverage scope (an unfiltered provider lookup returns every
# split on record for the symbol, so its coverage has no start date).
FULL_SYMBOL_HISTORY = "FULL_SYMBOL_HISTORY"
SPLIT_COVERAGE_SCOPES = (FULL_SYMBOL_HISTORY,)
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
        " session, where market_sessions holds it: the first 126 rows carry positions 1..126"
        " (the fixed study calendar, docs/27 section 1 item 8), later rows position null. An"
        " interim export made while market_sessions does not yet hold the 126th session (the"
        " planner schedules about 60 calendar days ahead) supplies the verified prefix it"
        " holds: positions 1..k, k < 126, contiguous from the registered first session, the"
        " data cut among them, no later row. The terminal read requires the complete calendar",
        columns=(
            _c("session_date", "date", note="market_sessions.session_date (exchange-local date)"),
            _c("position", "int", True, note="1..126 for the window's signal sessions; else null"),
            _c(
                "close_at",
                "timestamp",
                note="market_sessions.close_at (B1): the session's scheduled close; its New York"
                " date must equal session_date and its New York time be no earlier than 13:00"
                " (the early-close time), strictly increasing over the file",
            ),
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
                " unavailable (CUT_MARKER_MISSING; docs/27 sections 4 and 4.1). A non-null"
                " revision must also be listed in the registration's"
                " equivalent_revisions.signal (B2), else SIGNAL_REVISION_UNVERIFIED; " + PART_B,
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
                note="the one release bound to the study's registered source identity (W-47"
                " section 19.9: strategy_id, version, parameter_hash, code_hash and"
                " source_universe_policy_version), chosen from the union of the two release"
                " tables through that identity's cut marker and release binding; a release of"
                " another identity in the same session is never chosen and is not a conflict;"
                " null when the session has no release for the registered identity; " + PART_B,
            ),
            _c("release_policy_version", "text", True, note="the release's policy_version"),
            _c("release_decision_hash", "sha256", True, note="the release's full decision_hash"),
            _c(
                "release_dual_source_conflict",
                "bool",
                note="the registered source identity holds two releases for the session, in"
                " either table or one in each (B-3, Q8, as scoped by W-47 section 19.9.4):"
                " the session is then unavailable. Coexisting releases of other identities"
                " alone never set it; a foreign-identity evaluation still makes the session"
                " unavailable under the analysis's identity-mismatch rule; " + PART_B,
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
                note="git blob of S/research_completeness.py that produced this row's verdict"
                " (every row, a session without a release too). The terminal read requires it"
                " to equal the registration's implementation_pins.completeness_module on every"
                " row (B2); coverage mode counts mismatches; " + PART_B,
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
        " 12.3). Signal-time values only (no forward price, return, outcome or R): not"
        " return-bearing",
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
                note="the stored features->'universe'->>'latest_close' of the evaluation where"
                " attributable (S/workflows/champion_daily.py, universe snapshot: the close of"
                " the evaluation's own last input bar); null when absent. Used only for the ATR14"
                " characteristic; a null excludes the member from it and is counted",
            ),
            _c(
                "signal_bar_hash",
                "sha256",
                True,
                note="the last element of decision_snapshot->'bar_content_hashes' (the"
                " evaluation's signal-session input bar); null when absent. A MATURED"
                " observation needs it non-null and in the state's signal_bar_lineage_hashes,"
                " whose first element is the first element of the outcome's source_bar_hashes"
                " (B3, P5): the evaluation may have hashed a recorded revision of the original"
                " bar. A null is representable here and INVALID at analysis"
                " (SIGNAL_BAR_MISMATCH), not a schema error",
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

_SOURCE_BAR_HASHES_NOTE = (
    "shadow_candidate_outcomes.source_bar_hashes as stored (S/persistence/champion.py,"
    " persist_matured_shadow_outcomes): the signal-session bar's raw_content_hash first, then"
    " the raw_content_hash of each following session's bar through the horizon, horizon + 1"
    " entries"
)
_OUTCOME_META_COLUMNS = (
    _c("outcome_id", "text"),
    _c("evaluation_id", "uuid"),
    _c("horizon_sessions", "int"),
    _c("basis", "text"),
    _c("signal_session", "date"),
    _c("observed_through_session", "date"),
    _c("created_at", "timestamp"),
    _c("source_bar_hashes", "sha256_list", note=_SOURCE_BAR_HASHES_NOTE),
)

_register(
    FileSpec(
        name="outcomes.jsonl",
        source="shadow_candidate_outcomes",
        rows="every stored outcome row (horizons 1, 3, 5, 10) of an evaluations.jsonl row."
        " RETURN-BEARING: never opened by coverage-only mode",
        columns=(
            *_OUTCOME_META_COLUMNS,
            _c("signal_close", "decimal"),
            _c("horizon_close", "decimal"),
            _c("close_return", "decimal"),
        ),
        sort_key=("evaluation_id", "horizon_sessions"),
        unique=True,
    )
)

_register(
    FileSpec(
        name="outcome_meta.jsonl",
        source="shadow_candidate_outcomes (metadata projection, B4)",
        rows="exactly one row per outcomes.jsonl row, with that row's identity, horizon, basis,"
        " signal and maturity dates, creation time and source-bar hashes, equal column for"
        " column (the terminal read cross-checks it). No close, return, excursion or other"
        " price: this is what coverage-only mode reads for outcome presence",
        columns=_OUTCOME_META_COLUMNS,
        sort_key=("evaluation_id", "horizon_sessions"),
        unique=True,
    )
)

_register(
    FileSpec(
        name="outcome_states.jsonl",
        source="shadow_candidate_outcome_states (B-4)",
        rows="every terminal state row of an evaluations.jsonl row; " + PART_B + ". A MATURED"
        " row is a PRESENT observation only with affirmative verification evidence (B3; W-47"
        " 12.3 F4/F5, 13.2, 14.1 items 3 and 4); missing or contradictory evidence makes it"
        " INVALID with an explicit reason. An UNAVAILABLE row keeps its stored reason whatever"
        " its other columns hold",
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
            _c(
                "split_lookup_id",
                "text",
                True,
                note="identity of the stored dated split lookup used (F4); MATURED needs it",
            ),
            _c(
                "split_lookup_verified",
                "bool",
                True,
                note="the lookup read every page and the provider's valid empty-response"
                " contract is established (B-4, F5); MATURED needs exactly true; " + PART_B,
            ),
            _c(
                "split_coverage_scope",
                "text",
                True,
                note="FULL_SYMBOL_HISTORY or null (P3). FULL_SYMBOL_HISTORY: the lookup was"
                " unfiltered and F5 establishes complete unfiltered coverage of the symbol's"
                " split history, which meets the start-of-coverage requirement without a"
                " split_coverage_from date. Any other value is a schema error; " + PART_B,
            ),
            _c(
                "split_coverage_from",
                "date",
                True,
                note="first date the verified split coverage spans. MATURED needs it on or"
                " before the signal session, or null with split_coverage_scope"
                " FULL_SYMBOL_HISTORY (a date given with that scope must still be on or before"
                " the signal session); null with a null scope is INVALID; " + PART_B,
            ),
            _c(
                "split_coverage_through",
                "date",
                True,
                note="last date the verified split coverage spans; MATURED needs it on or after"
                " required_coverage_through",
            ),
            _c(
                "bars_first_stored_from",
                "date",
                True,
                note="earliest New York date of daily_bars.ingested_at over every stored bar from"
                " the signal session through the horizon session (13.2, 14.1 item 3); MATURED"
                " needs it, on or after the signal session; " + PART_B,
            ),
            _c(
                "bars_first_stored_through",
                "date",
                True,
                note="latest such New York date (a late intermediate backfill pushes it out);"
                " MATURED needs it; " + PART_B,
            ),
            _c(
                "required_coverage_through",
                "date",
                True,
                note="max(horizon session, bars_first_stored_through) as Part B derived it from"
                " all window bars (14.1 item 3, condition 3); MATURED needs it, and the analysis"
                " checks it is on or after both; " + PART_B,
            ),
            _c(
                "adjustment_vintage_verified",
                "bool",
                True,
                note="Part B's adjustment-vintage verification result: no split in"
                " (signal, horizon] and none in (earliest, latest first-stored date], on"
                " verified coverage (14.1 item 3). MATURED needs exactly true; " + PART_B,
            ),
            _c(
                "source_bar_hashes",
                "sha256_list",
                True,
                note="the source-bar hashes the state was verified on, in the same order as"
                " the outcome's (" + _SOURCE_BAR_HASHES_NOTE + "); MATURED needs horizon + 1"
                " entries equal to outcome_meta.jsonl's; " + PART_B,
            ),
            _c(
                "signal_bar_lineage_hashes",
                "sha256_list",
                True,
                note="P5: the raw_content_hash lineage of the signal-session bar of the same"
                " instrument, session, provider and basis, recorded up to evidence_cutoff, in"
                " recording order: element 0 the original stored bar's hash (the outcome's"
                " first source_bar_hashes entry), later elements its recorded revisions. A"
                " MATURED row needs a non-empty lineage without repeats, element 0 equal to"
                " source_bar_hashes[0], and the evaluation's signal_bar_hash non-null and in"
                " it; otherwise INVALID. A null lineage is representable here and INVALID at"
                " analysis, not a schema error; " + PART_B,
            ),
            _c(
                "close_revision_count",
                "int",
                True,
                note="later versions changing the close (F4); never changes the outcome; MATURED"
                " needs a non-negative value",
            ),
            _c("evidence_cutoff", "timestamp", True),
            _c(
                "deployed_revision_at_materialisation",
                "text",
                True,
                note="deployed revision when the state was written (13.3 item 3). A MATURED row"
                " needs it listed in the registration's equivalent_revisions.materialisation"
                " (B2), else the observation is INVALID (MATERIALISATION_REVISION_UNVERIFIED)",
            ),
            _c(
                "recorded_at",
                "timestamp",
                note="when the state was written; at or before the manifest's snapshot_utc, and"
                " for MATURED at or after the horizon session's close_at, with neither its New"
                " York date nor that of the outcome's created_at before bars_first_stored_through"
                " (B3 chronology: an outcome cannot predate a source bar's first storage)",
            ),
        ),
        sort_key=("evaluation_id", "horizon_sessions"),
        unique=True,
    )
)

_register(
    FileSpec(
        name="qqq_closes.jsonl",
        source="daily_bars (QQQ, massive, split-adjusted-dividend-unadjusted, VALID, complete)",
        rows="one row per calendar.jsonl session; close null where no such bar is stored."
        " RETURN-BEARING: never opened by coverage-only mode",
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
        rows="one row per evaluations.jsonl row with candidate_present true. RETURN-BEARING"
        " (realized R): never opened by coverage-only mode",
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
    ("outcome_states.jsonl", "split_coverage_scope"): SPLIT_COVERAGE_SCOPES,
    ("plans.jsonl", "plan_state"): PLAN_STATES,
}

# Files a coverage-only run opens (docs/27 section 5): no outcome price or return, no QQQ
# price, no plan or realized R (B4).
COVERAGE_FILES = (
    "calendar.jsonl",
    "sessions.jsonl",
    "members.jsonl",
    "evaluations.jsonl",
    "outcome_meta.jsonl",
    "outcome_states.jsonl",
)
RETURN_BEARING_FILES = ("outcomes.jsonl", "qqq_closes.jsonl", "plans.jsonl")
ALL_FILES = tuple(FILES)
if set(COVERAGE_FILES) | set(RETURN_BEARING_FILES) != set(ALL_FILES) or set(COVERAGE_FILES) & set(
    RETURN_BEARING_FILES
):
    raise AssertionError("every file is either a coverage file or return-bearing")

# Names of the implementation pins (B2). The first four are the files the analysis imports and
# runs; it computes their git blobs itself. The last two are compared with what the export
# reports (sessions.jsonl completeness_module_blob, the manifest's export_query_blob).
SELF_CHECKED_PINS = ("docs27_analysis", "docs27_schema", "cp13_schema", "evidence_stats")
REPORTED_PINS = ("completeness_module", "export_query")
IMPLEMENTATION_PIN_KEYS = SELF_CHECKED_PINS + REPORTED_PINS

REGISTRATION_KEYS = {
    "registration_version": REGISTRATION_VERSION,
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
    "cut_completion_criterion": "text pin (B1): the identifier of the cut-completion criterion"
    " frozen at registration; the terminal manifest's data_cut.completion.criterion must equal"
    " it",
    "equivalent_revisions": "{signal: {revision: assessment reference}, materialisation:"
    " {revision: assessment reference}} (B2; docs/27 4.1). The registered revision is listed"
    " like any other; a revision absent from the relevant map is unverified. The two maps are"
    " separate: a signal-side assessment never verifies a materialisation",
    "implementation_pins": "{" + ", ".join(IMPLEMENTATION_PIN_KEYS) + "}: 40-hex git blob ids"
    " (B2; docs/27 4.2). The analysis verifies the first four against the files it runs, the"
    " completeness module against every sessions.jsonl row and the export query against the"
    " manifest",
}


Row = dict[str, Any]


def is_commit(value: Any) -> bool:
    """40 lowercase hex (a commit or a git blob id)."""
    return (
        isinstance(value, str)
        and len(value) == 40
        and all(ch in "0123456789abcdef" for ch in value)
    )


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
        "export_query_blob",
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
    if not is_commit(commit):
        raise ExportError(f"{MANIFEST_NAME}: query_commit must be 40 lowercase hex")
    if not is_commit(manifest["export_query_blob"]):
        raise ExportError(f"{MANIFEST_NAME}: export_query_blob must be 40 lowercase hex")
    cut = manifest["data_cut"]
    if (
        not isinstance(cut, dict)
        or set(cut) != {"cut_id", "cut_session", "terminal", "completion"}
        or not isinstance(cut["cut_id"], str)
        or not cut["cut_id"]
        or not isinstance(cut["terminal"], bool)
    ):
        raise ExportError(
            f"{MANIFEST_NAME}: data_cut must be {{cut_id, cut_session, terminal, completion}}"
        )
    try:
        cut_session = parse_date(cut["cut_session"])
    except ValueError as error:
        raise ExportError(f"{MANIFEST_NAME}: data_cut.cut_session: {error}") from error
    completion = cut["completion"]
    parsed_completion: dict[str, Any] | None = None
    if completion is not None:
        if (
            not isinstance(completion, dict)
            or set(completion) != {"criterion", "maturation_completed_utc"}
            or not isinstance(completion["criterion"], str)
            or not completion["criterion"]
        ):
            raise ExportError(
                f"{MANIFEST_NAME}: data_cut.completion must be null or"
                " {criterion, maturation_completed_utc}"
            )
        try:
            completed = parse_timestamp(completion["maturation_completed_utc"])
        except ValueError as error:
            raise ExportError(f"{MANIFEST_NAME}: data_cut.completion: {error}") from error
        parsed_completion = {
            "criterion": completion["criterion"],
            "maturation_completed_utc": completed,
        }
    files = manifest["files"]
    if (
        not isinstance(files, dict)
        or not set(COVERAGE_FILES) <= set(files)
        or not set(files) <= set(FILES)
    ):
        raise ExportError(
            f"{MANIFEST_NAME}: files must list every one of {sorted(COVERAGE_FILES)} and"
            f" nothing outside {sorted(FILES)}"
        )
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
        "export_query_blob": manifest["export_query_blob"],
        "data_cut": {
            "cut_id": cut["cut_id"],
            "cut_session": cut_session,
            "terminal": cut["terminal"],
            "completion": parsed_completion,
        },
        "files": {name: dict(entry) for name, entry in sorted(files.items())},
    }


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


def load_files(
    export_dir: Path, manifest: Mapping[str, Any], names: Sequence[str]
) -> dict[str, list[Row]]:
    """Verify the named files' SHA-256 and row counts, then parse and validate them.

    Nothing is parsed until every named file's bytes match the manifest; a file not named is
    never opened, hashed or parsed.
    """
    raw: dict[str, list[bytes]] = {}
    for name in names:
        if name not in FILES:
            raise AssertionError(name)
        entry = manifest["files"].get(name)
        if entry is None:
            raise ExportError(f"{name}: not listed in the manifest")
        path = export_dir / name
        if not path.is_file():
            raise ExportError(f"{name}: missing")
        if sha256_file(path) != entry["sha256"]:
            raise ExportError(f"{name}: SHA-256 does not match the manifest")
        lines = _read_lines(path, name)
        if len(lines) != entry["rows"]:
            raise ExportError(f"{name}: row count {len(lines)} != manifest {entry['rows']}")
        raw[name] = lines
    return {name: parse_rows(FILES[name], raw[name]) for name in names}


def load_export(
    export_dir: Path, names: Sequence[str]
) -> tuple[dict[str, Any], dict[str, list[Row]]]:
    """The manifest, then ``load_files`` for the named files only."""
    manifest = load_manifest(export_dir)
    return manifest, load_files(export_dir, manifest, names)


def describe() -> list[Mapping[str, Any]]:
    """The contract as data (for the export query author and the result provenance)."""
    return [
        {
            "file": spec.name,
            "source": spec.source,
            "rows": spec.rows,
            "sort_key": list(spec.sort_key),
            "unique": spec.unique,
            "return_bearing": spec.name in RETURN_BEARING_FILES,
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
