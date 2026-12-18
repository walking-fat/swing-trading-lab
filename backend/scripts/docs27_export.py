"""docs/27 study export: one read-only snapshot written to the ``docs27-export-v3`` contract.

Specification: ``scripts.docs27_schema`` (the contract: file names, columns, kinds, nulls and
sort orders) and docs/reviews/2026-12-14-w47-kill-record-design.md (Part B, sections 18 and
19). Completeness comes from ``S/research_completeness.py`` and nothing else (F3).

    python -m scripts.docs27_export --out /tmp/docs27-export --query-commit <40-hex> \\
        --registration <registration.json> --cut-id <id> --cut-session YYYY-MM-DD \\
        [--terminal] [--planned-extraction-utc 2026-12-29T03:00:00Z]

* One ``REPEATABLE READ READ ONLY`` transaction, rolled back; ``DATABASE_URL`` from the
  environment, never printed. Refuses a non-empty output directory; every file is validated
  with the schema's parser before anything is written and the manifest is written last.
* The registered source identity (19.9.1) is the registration's four strategy pins plus its
  ``universe_policy_version``'s family; release selection and the dual-source conflict are
  scoped to it (19.9.4). The evaluation population is every Champion Paper evaluation of a
  window session under any identity (docs27-export-v3, unchanged).

Rules this script fixes where the contract leaves the source open:
* Operating state at the cut: the latest ``paper_strategy_activation_events`` row at or
  before the session's cut marker reservation (``close_at + 20 minutes`` when there is no
  marker): ACTIVE when it grants Paper authority; IDLE_AFTER_KILL when it carries a
  checkpoint-kill code; TIMED_PAUSE when it carries the W-36 B pause code; OTHER_FREEZE for
  any other FROZEN row; UNKNOWN when there is no row.
* ``cut_provenance_demonstrated``: false when a later cycle of the session's cut ran under
  another deployed revision (``EVALUATION_CUT_REVISION_CHANGED`` audit rows), else true; null
  with no marker.
* ``data_cut.completion``: the earliest ``shadow_maturation_passes`` row (by ``completed_at``)
  with ``completed_session = cut_session``, criterion ``w47b-post-refresh-maturation-v1`` and
  ``refresh_started_at >= close_at(cut_session)`` (18.2); null when none exists.
* Plan state: no plan NOT_PUBLISHED; a plan with no entry fill PUBLISHED_UNFILLED; an entry
  fill without a CLOSED lifecycle event FILLED_OPEN; with one FILLED_CLOSED, ``realized_r``
  from the Kill 2 population (null when not computable, never zero).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from scripts import docs27_schema as sc
from swing_trading_assistant import research_completeness
from swing_trading_assistant.evaluation_only import SourceIdentity
from swing_trading_assistant.paper_universe import universe_policy_for_version
from swing_trading_assistant.persistence.evaluation_cut import read_marker
from swing_trading_assistant.shadow_outcome_states import MATURATION_CRITERION
from swing_trading_assistant.strategy import checkpoint_kill

ExportError = sc.ExportError
Row = dict[str, Any]
_COMMIT = re.compile(r"[0-9a-f]{40}")
BEGIN = "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
PAUSE_CODE = "PAPER_RUNTIME_GUARD_TIMED_PAUSE"
KILL_CODES = (checkpoint_kill.CHECKPOINT_KILL_2_REASON, checkpoint_kill.CHECKPOINT_KILL_3_REASON)
_ENTRY = "ENTRY"


def git_blob_id(path: Path) -> str:
    data = path.read_bytes()
    return hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()


def completeness_module_blob() -> str:
    return git_blob_id(Path(research_completeness.__file__))


def export_query_blob() -> str:
    return git_blob_id(Path(__file__))


@dataclass(frozen=True, slots=True)
class StudyPins:
    """What the export needs from the registration (docs27_schema REGISTRATION_KEYS)."""

    identity: SourceIdentity
    universe_policy_version: str
    window_first_signal_session: date

    @classmethod
    def from_registration(cls, data: Mapping[str, Any]) -> StudyPins:
        policy = str(data["universe_policy_version"])
        family = universe_policy_for_version(policy)
        return cls(
            identity=SourceIdentity(
                strategy_id=str(data["strategy_id"]), version=str(data["strategy_version"]),
                parameter_hash=str(data["parameter_hash"]), code_hash=str(data["code_hash"]),
                source_universe_policy_version=family.complete_version,
            ),
            universe_policy_version=policy,
            window_first_signal_session=sc.parse_date(data["window_first_signal_session"]),
        )


# ================================================================================ encoding


def _encode(value: Any) -> Any:
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ExportError("naive timestamp from the database")
        return value.astimezone(UTC).isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (list, tuple)):
        return [_encode(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _encode(item) for key, item in value.items()}
    if hasattr(value, "hex") and type(value).__name__ == "UUID":
        return str(value)
    return value


def render_file(name: str, rows: Iterable[Row]) -> bytes:
    """Encode, sort by the declared key and validate with the schema's own parser."""
    spec = sc.FILES[name]
    keyed: list[tuple[tuple[Any, ...], str]] = []
    for row in rows:
        if set(row) != set(spec.column_names):
            raise ExportError(f"{name}: export row columns differ from the schema")
        encoded = {column: _encode(row[column]) for column in spec.column_names}
        kinds = {column.name: column.kind for column in spec.columns}
        try:
            key = tuple(
                sc.PARSERS[kinds[column]](encoded[column]) for column in spec.sort_key
            )
        except (TypeError, ValueError) as error:
            raise ExportError(f"{name}: sort column unparseable ({error})") from error
        keyed.append((key, json.dumps(encoded, separators=(",", ":"), sort_keys=False)))
    keyed.sort(key=lambda item: item[0])
    lines = [line.encode("utf-8") for _, line in keyed]
    sc.parse_rows(spec, lines)
    return b"".join(line + b"\n" for line in lines)


# ================================================================================= reading


def _all(session: Session, query: str, params: Mapping[str, Any] | None = None) -> list[Row]:
    return [dict(row) for row in session.execute(text(query), dict(params or {})).mappings()]


def _operating_state(row: Mapping[str, Any] | None) -> str:
    if row is None:
        return "UNKNOWN"
    codes = row["reason_codes"] if isinstance(row["reason_codes"], list) else []
    if row["action"] != "FROZEN" and row["paper_authority"]:
        return "ACTIVE"
    if any(code in codes for code in KILL_CODES):
        return "IDLE_AFTER_KILL"
    if PAUSE_CODE in codes:
        return "TIMED_PAUSE"
    return "OTHER_FREEZE"


def calendar_rows(session: Session, pins: StudyPins, cut_session: date) -> list[Row]:
    rows = _all(session, """
        SELECT session_date, close_at FROM market_sessions
        WHERE session_date BETWEEN :first AND :cut ORDER BY session_date
    """, {"first": pins.window_first_signal_session, "cut": cut_session})
    return [
        {"session_date": row["session_date"], "position": index, "close_at": row["close_at"]}
        for index, row in enumerate(rows, start=1)
    ]


def session_rows(
    session: Session, pins: StudyPins, calendar: Sequence[Row],
) -> tuple[list[Row], list[Row]]:
    """sessions.jsonl and members.jsonl, completeness from research_completeness only."""
    blob = completeness_module_blob()
    sessions: list[Row] = []
    members: list[Row] = []
    for entry in calendar:
        day = entry["session_date"]
        verdict = research_completeness.assess_session(
            session, identity=pins.identity,
            registered_policy_version=pins.universe_policy_version, signal_session=day,
        )
        marker = read_marker(session, pins.identity, day)
        at = marker.reserved_at if marker is not None else entry["close_at"] + timedelta(
            minutes=20)
        latest = session.execute(text("""
            SELECT id, action, reason_codes, paper_authority
            FROM paper_strategy_activation_events WHERE occurred_at <= :at
            ORDER BY occurred_at DESC, id DESC LIMIT 1
        """), {"at": at}).mappings().one_or_none()
        sessions.append({
            "signal_session": day,
            "position": entry["position"],
            "operating_state": _operating_state(latest),
            "activation_event_id": None if latest is None else str(latest["id"]),
            "activation_reason_codes": (
                None if latest is None else [str(code) for code in latest["reason_codes"]]
            ),
            "cut_mode": verdict.cut_mode,
            "deployed_revision_at_signal": verdict.deployed_revision_at_signal,
            "cut_provenance_demonstrated": verdict.cut_provenance_demonstrated,
            "release_source": verdict.release_source,
            "release_policy_version": verdict.release_policy_version,
            "release_decision_hash": verdict.release_decision_hash,
            "release_dual_source_conflict": verdict.release_dual_source_conflict,
            "release_decision_hash_verified": verdict.release_decision_hash_verified,
            "release_membership_verified": verdict.release_membership_verified,
            "research_population_complete": verdict.research_population_complete,
            "required_member_count": verdict.required_member_count,
            "quarantined_member_count": verdict.quarantined_member_count,
            "study_session_complete": verdict.study_session_complete,
            "completeness_failures": list(verdict.completeness_failures),
            "completeness_module_blob": blob,
        })
        for member in verdict.members:
            members.append({
                "signal_session": day, "symbol": member.symbol, "bucket": member.bucket,
                "tier": member.tier,
            })
    return sessions, members


def _get(mapping: Any, *path: str) -> Any:
    value = mapping
    for key in path:
        if not isinstance(value, Mapping):
            return None
        value = value.get(key)
    return value


def _decimal_text(value: Any) -> str | None:
    return None if value is None else str(value)


def evaluation_rows(session: Session, calendar: Sequence[Row]) -> list[Row]:
    if not calendar:
        return []
    rows = _all(session, """
        SELECT evaluation.id, evaluation.signal_session, evaluation.instrument_id,
               instrument.symbol, evaluation.created_at, evaluation.status,
               evaluation.decision_snapshot, evaluation.rejection_reasons
        FROM strategy_evaluations evaluation
        JOIN instruments instrument ON instrument.id = evaluation.instrument_id
        WHERE evaluation.signal_session BETWEEN :first AND :cut
    """, {"first": calendar[0]["session_date"], "cut": calendar[-1]["session_date"]})
    result: list[Row] = []
    for row in rows:
        snapshot = row["decision_snapshot"] if isinstance(row["decision_snapshot"], dict) else {}
        candidate = snapshot.get("candidate")
        features = snapshot.get("features")
        selection = snapshot.get("portfolio_selection")
        hashes = snapshot.get("bar_content_hashes")
        result.append({
            "evaluation_id": str(row["id"]),
            "signal_session": row["signal_session"],
            "instrument_id": str(row["instrument_id"]),
            "symbol": row["symbol"],
            "created_at": row["created_at"],
            "strategy_id": snapshot.get("strategy_id"),
            "strategy_version": snapshot.get("strategy_version"),
            "parameter_hash": snapshot.get("parameter_hash"),
            "code_hash": snapshot.get("code_hash"),
            "status": row["status"],
            "candidate_present": isinstance(candidate, Mapping),
            "entry_trigger": _decimal_text(_get(candidate, "entry_trigger")),
            "initial_stop": _decimal_text(_get(candidate, "initial_stop")),
            "maximum_entry": _decimal_text(_get(candidate, "maximum_entry")),
            "pullback_low": _decimal_text(_get(candidate, "pullback_low")),
            "atr14": _decimal_text(_get(candidate, "atr14")),
            "signal_close": _decimal_text(_get(features, "universe", "latest_close")),
            "signal_bar_hash": (
                hashes[-1] if isinstance(hashes, list) and hashes else None
            ),
            "priority": _get(features, "priority"),
            "universe_version": _get(features, "universe", "version"),
            "universe_bucket": _get(features, "universe", "bucket"),
            "universe_origin": _get(features, "universe", "origin"),
            "sector": _get(features, "universe", "sector"),
            "candidate_exclusion": _get(features, "candidate_exclusion"),
            "selected": _get(selection, "selected"),
            "selection_rank": _get(selection, "selection_rank"),
            "reason_codes": _get(selection, "reason_codes"),
            "rejection_reasons": list(row["rejection_reasons"] or []),
        })
    return result


def outcome_rows(session: Session, evaluation_ids: Sequence[str]) -> tuple[list[Row], list[Row]]:
    rows = _all(session, """
        SELECT id, evaluation_id, horizon_sessions, basis, signal_session,
               observed_through_session, created_at, source_bar_hashes, signal_close,
               horizon_close, close_return
        FROM shadow_candidate_outcomes WHERE evaluation_id = ANY(CAST(:ids AS uuid[]))
    """, {"ids": list(evaluation_ids)})
    meta_columns = sc.FILES["outcome_meta.jsonl"].column_names
    outcomes, meta = [], []
    for row in rows:
        common = {
            "outcome_id": str(row["id"]), "evaluation_id": str(row["evaluation_id"]),
            "horizon_sessions": row["horizon_sessions"], "basis": row["basis"],
            "signal_session": row["signal_session"],
            "observed_through_session": row["observed_through_session"],
            "created_at": row["created_at"], "source_bar_hashes": row["source_bar_hashes"],
        }
        meta.append({name: common[name] for name in meta_columns})
        outcomes.append({
            **common, "signal_close": str(row["signal_close"]),
            "horizon_close": str(row["horizon_close"]),
            "close_return": str(row["close_return"]),
        })
    return outcomes, meta


def state_rows(session: Session, evaluation_ids: Sequence[str]) -> list[Row]:
    rows = _all(session, """
        SELECT evaluation_id, horizon_sessions, state, reason, adjustment_basis,
               split_lookup_id, split_lookup_verified, split_coverage_scope,
               split_coverage_from, split_coverage_through, bars_first_stored_from,
               bars_first_stored_through, required_coverage_through,
               adjustment_vintage_verified, source_bar_hashes, signal_bar_lineage_hashes,
               close_revision_count, evidence_cutoff, deployed_revision_at_materialisation,
               recorded_at
        FROM shadow_candidate_outcome_states
        WHERE evaluation_id = ANY(CAST(:ids AS uuid[]))
    """, {"ids": list(evaluation_ids)})
    for row in rows:
        row["evaluation_id"] = str(row["evaluation_id"])
        row["split_lookup_id"] = (
            None if row["split_lookup_id"] is None else str(row["split_lookup_id"])
        )
    return rows


def qqq_rows(session: Session, calendar: Sequence[Row]) -> list[Row]:
    bars = {
        row["session_date"]: row for row in _all(session, """
            SELECT bar.session_date, bar.close, bar.raw_content_hash, bar.ingested_at
            FROM daily_bars bar JOIN instruments instrument ON instrument.id = bar.instrument_id
            WHERE instrument.symbol = 'QQQ' AND bar.provider = 'massive'
              AND bar.adjustment_basis = 'split-adjusted-dividend-unadjusted'
              AND bar.quality_status = 'VALID' AND bar.is_complete = true
        """)
    }
    result = []
    for entry in calendar:
        bar = bars.get(entry["session_date"])
        result.append({
            "session_date": entry["session_date"],
            "close": None if bar is None else str(bar["close"]),
            "raw_content_hash": None if bar is None else bar["raw_content_hash"],
            "first_stored_at": None if bar is None else bar["ingested_at"],
        })
    return result


def plan_rows(session: Session, evaluations: Sequence[Row], *, as_of: datetime) -> list[Row]:
    population = checkpoint_kill.load_kill2_population(
        checkpoint_kill.session_runner(session), as_of=as_of,
    )
    realized = {row.plan_id: row.r for row in population.rows}
    plans = {
        str(row["evaluation_id"]): row for row in _all(session, """
            SELECT evaluation.id AS evaluation_id, plan.id AS plan_id,
                   EXISTS (SELECT 1 FROM paper_fill_observations fill
                           JOIN order_intents intent ON intent.id = fill.order_intent_id
                           WHERE intent.trade_plan_id = plan.id
                             AND intent.purpose = :entry) AS entry_filled,
                   EXISTS (SELECT 1 FROM paper_exit_events event
                           WHERE event.trade_plan_id = plan.id
                             AND event.phase = 'CLOSED') AS closed
            FROM strategy_evaluations evaluation
            JOIN signals signal ON signal.instrument_id = evaluation.instrument_id
             AND signal.strategy_version_id = evaluation.strategy_version_id
             AND signal.decision_hash = evaluation.decision_hash
            JOIN trade_plans plan ON plan.signal_id = signal.id
            WHERE evaluation.id = ANY(CAST(:ids AS uuid[]))
        """, {"ids": [row["evaluation_id"] for row in evaluations], "entry": _ENTRY})
    }
    result = []
    for evaluation in evaluations:
        if not evaluation["candidate_present"]:
            continue
        plan = plans.get(evaluation["evaluation_id"])
        if plan is None:
            state, plan_id, r = "NOT_PUBLISHED", None, None
        elif not plan["entry_filled"]:
            state, plan_id, r = "PUBLISHED_UNFILLED", str(plan["plan_id"]), None
        elif not plan["closed"]:
            state, plan_id, r = "FILLED_OPEN", str(plan["plan_id"]), None
        else:
            plan_id = str(plan["plan_id"])
            value = realized.get(plan_id)
            state, r = "FILLED_CLOSED", None if value is None else str(value)
        result.append({"evaluation_id": evaluation["evaluation_id"], "plan_state": state,
                       "plan_id": plan_id, "realized_r": r})
    return result


def maturation_completion(session: Session, cut_session: date) -> dict[str, Any] | None:
    """18.2: the earliest qualifying post-refresh pass for the cut session, or None."""
    row = session.execute(text("""
        SELECT pass.completed_at FROM shadow_maturation_passes pass
        JOIN market_sessions market ON market.session_date = pass.completed_session
        WHERE pass.completed_session = :cut AND pass.criterion_id = :criterion
          AND pass.refresh_started_at >= market.close_at
        ORDER BY pass.completed_at, pass.id LIMIT 1
    """), {"cut": cut_session, "criterion": MATURATION_CRITERION}).mappings().one_or_none()
    if row is None:
        return None
    return {
        "criterion": MATURATION_CRITERION,
        "maturation_completed_utc": row["completed_at"].astimezone(UTC).isoformat(),
    }


@dataclass(frozen=True, slots=True)
class Snapshot:
    snapshot_utc: datetime
    files: Mapping[str, list[Row]]
    completion: dict[str, Any] | None


def read_snapshot(session: Session, pins: StudyPins, cut_session: date) -> Snapshot:
    """Every read in one snapshot. The caller owns the (read-only, rolled back) transaction."""
    snapshot_utc = session.execute(text("SELECT statement_timestamp()")).scalar_one()
    calendar = calendar_rows(session, pins, cut_session)
    if not calendar or calendar[-1]["session_date"] != cut_session:
        raise ExportError("the cut session is not a stored market session of the window")
    sessions, members = session_rows(session, pins, calendar)
    evaluations = evaluation_rows(session, calendar)
    ids = [row["evaluation_id"] for row in evaluations]
    outcomes, meta = outcome_rows(session, ids)
    return Snapshot(
        snapshot_utc=snapshot_utc,
        files={
            "calendar.jsonl": calendar,
            "sessions.jsonl": sessions,
            "members.jsonl": members,
            "evaluations.jsonl": evaluations,
            "outcomes.jsonl": outcomes,
            "outcome_meta.jsonl": meta,
            "outcome_states.jsonl": state_rows(session, ids),
            "qqq_closes.jsonl": qqq_rows(session, calendar),
            "plans.jsonl": plan_rows(session, evaluations, as_of=snapshot_utc),
        },
        completion=maturation_completion(session, cut_session),
    )


def _check_out_dir(out_dir: Path) -> None:
    if out_dir.exists() and (not out_dir.is_dir() or any(out_dir.iterdir())):
        raise ExportError(f"{out_dir} is not an empty directory; the export never overwrites")


def export(
    session: Session, out_dir: Path, *, pins: StudyPins, query_commit: str, cut_id: str,
    cut_session: date, terminal: bool, planned_extraction_utc: datetime | None,
) -> dict[str, Any]:
    if not _COMMIT.fullmatch(query_commit):
        raise ExportError("--query-commit must be 40 lowercase hex characters")
    _check_out_dir(out_dir)
    snapshot = read_snapshot(session, pins, cut_session)
    rendered = {name: render_file(name, snapshot.files[name]) for name in sc.FILES}
    out_dir.mkdir(parents=True, exist_ok=True)
    entries: dict[str, dict[str, Any]] = {}
    for name, data in rendered.items():
        (out_dir / name).write_bytes(data)
        entries[name] = {"sha256": hashlib.sha256(data).hexdigest(), "rows": data.count(b"\n")}
    manifest = {
        "schema_version": sc.SCHEMA_VERSION,
        "snapshot_utc": snapshot.snapshot_utc.astimezone(UTC).isoformat(),
        "planned_extraction_utc": (
            None if planned_extraction_utc is None
            else planned_extraction_utc.astimezone(UTC).isoformat()
        ),
        "query_commit": query_commit,
        "export_query_blob": export_query_blob(),
        "data_cut": {
            "cut_id": cut_id, "cut_session": cut_session.isoformat(), "terminal": terminal,
            "completion": snapshot.completion,
        },
        "files": entries,
    }
    (out_dir / sc.MANIFEST_NAME).write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    sc.load_export(out_dir, tuple(sc.FILES))
    return manifest


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--query-commit", required=True)
    parser.add_argument("--registration", type=Path, required=True)
    parser.add_argument("--cut-id", required=True)
    parser.add_argument("--cut-session", required=True)
    parser.add_argument("--terminal", action="store_true")
    parser.add_argument("--planned-extraction-utc", default=None)
    args = parser.parse_args(argv)
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        raise SystemExit("docs/27 export: DATABASE_URL is not set")
    engine = create_engine(database_url, connect_args={
        "options": "-c default_transaction_read_only=on"})
    try:
        pins = StudyPins.from_registration(
            json.loads(args.registration.read_text(encoding="utf-8")))
        planned = (
            None if args.planned_extraction_utc is None
            else sc.parse_timestamp(args.planned_extraction_utc)
        )
        with engine.connect() as connection:
            transaction = connection.begin()
            try:
                connection.execute(text(BEGIN))
                manifest = export(
                    Session(bind=connection), args.out, pins=pins,
                    query_commit=args.query_commit, cut_id=args.cut_id,
                    cut_session=sc.parse_date(args.cut_session), terminal=args.terminal,
                    planned_extraction_utc=planned,
                )
            finally:
                transaction.rollback()
    except (ExportError, ValueError, KeyError) as error:
        raise SystemExit(f"docs/27 export stopped: {error}") from None
    finally:
        engine.dispose()
    print(f"out: {args.out}")
    print(f"snapshot_utc: {manifest['snapshot_utc']}")
    for name, entry in manifest["files"].items():
        print(f"{name}: {entry['rows']} rows")
    return 0


if __name__ == "__main__":
    sys.exit(main())
