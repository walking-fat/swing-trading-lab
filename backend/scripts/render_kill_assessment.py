"""Read-only render of the Kill 2 and Kill 3 records (W-47 Part A, K3). Never writes or mails.

Usage (from backend/):

    python -m scripts.render_kill_assessment --database-url "$DATABASE_URL"
    python -m scripts.render_kill_assessment --psql-command "ssh swing-paper ... psql -qAt ..."

Prints, for each rule (CP1-4 Kill 2, then Kill 3 of
docs/reviews/2026-12-15-kill3-procedure.md), the stored
``paper_checkpoint_kill_assessments`` rows, open UNKNOWN incidents with their
escalation deadline (two completed market sessions from detection), the
reconciliation findings and a fresh reading (labelled NOT STORED); then the kill
activations with the breach records they carry or link (K3-8), and the A4a
outstanding-entry report: the detection snapshot, entries still unresolved,
every later entry fill with executed_at and observed_at apart, and the time each
entry reached a terminal state. Every query runs in a read-only transaction.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from scripts.render_weekly_digest import psql_runner, sqlalchemy_runner
from swing_trading_assistant.strategy import checkpoint_kill as ck

KILL_EVENT_SQL = """
SELECT CAST(activation.id AS text) AS activation_event_id, activation.occurred_at,
       activation.reason_codes, audit.action, audit.event_data
FROM paper_strategy_activation_events activation
JOIN audit_events audit ON audit.entity_id = activation.id
WHERE audit.action IN ('PAPER_CHECKPOINT_KILL_RECORDED',
                       'PAPER_CHECKPOINT_KILL_HARD_FREEZE_RECORDED',
                       'PAPER_CHECKPOINT_KILL_BREACH_LINKED')
ORDER BY activation.occurred_at, activation.id
"""


def render(run: ck.QueryRunner, *, now: datetime) -> str:
    lines: list[str] = [
        "Checkpoint kill record (" + ", ".join(
            f"{rule.label} {rule.policy_version}" for rule in ck.RULES)
        + f"), rendered {now.astimezone(UTC).isoformat()} (UTC). Read-only."]
    population = ck.load_kill2_population(run, as_of=now)
    for rule in ck.RULES:
        lines.extend(_rule_report(run, rule, population, now=now))
    lines.extend(_kill_report(run))
    lines.extend(_entry_report(run))
    return "\n".join(lines) + "\n"


def _rule_report(
    run: ck.QueryRunner, rule: ck.KillRule, population: ck.Kill2Population, *, now: datetime,
) -> list[str]:
    """One rule's own rows, incident, findings and fresh walk (K3-8)."""
    records = ck.stored_records(run, rule=rule.rule)
    lines = ["", f"== {rule.label} ({rule.rule}, {rule.policy_version}) ==",
             f"Stored rows: {len(records)}"]
    for row in records:
        lines.append(
            f"  {row['kind']:<22} {row['status']:<7} n={row['triggering_trade_count']} "
            f"plan={row['triggering_plan_id']} closed_at={_iso(row['triggering_closed_at'])} "
            f"detected_at={_iso(row['detected_at'])} cum={row['cumulative_r']} "
            f"avg={row['average_r']} hash={str(row['evidence_hash'])[:16]} id={row['id']}"
        )
        if row["kind"] in {rule.reading_kind, rule.reading_unknown_kind}:
            deadline = ck.reading_report_deadline(run, detected_at=row["detected_at"])
            lines.append(f"    report the {rule.threshold}-trade reading by {_iso(deadline)} "
                         "(one market session from detection)")
        if row["kind"] == ck.KIND_FINDING:
            lines.append(f"    finding: {json.dumps(_json(row['finding']), sort_keys=True)}")
    incident = ck.open_incident(records)
    lines.append("")
    if incident is None:
        lines.append("Open UNKNOWN incident: none")
    else:
        deadline = ck.escalation_deadline(run, detected_at=incident["detected_at"])
        overdue = deadline is not None and now > deadline
        lines.append(
            f"Open UNKNOWN incident {incident['id']}: detected {_iso(incident['detected_at'])}; "
            f"resolve or escalate by {_iso(deadline)} (two completed market sessions from "
            f"detection){' OVERDUE' if overdue else ''}."
        )
        for item in _json(incident["unknown_reasons"]) or ():
            lines.append(f"    position {item.get('position')}: plan {item.get('plan_id')} "
                         f"{', '.join(item.get('reasons') or ())}")
    fresh = ck.assess(population.rows, rule=rule)
    lines.append("")
    lines.append("Fresh reading (NOT STORED; computed now from the journal):")
    lines.append(f"  eligible closes {fresh.closed_count}; never-filled excluded "
                 f"{len(population.never_filled)}; current {fresh.current}")
    if fresh.latest is not None:
        lines.append(f"  latest complete n={fresh.latest.n} cum={fresh.latest.cumulative_r} "
                     f"avg={fresh.latest.average_r}")
    if fresh.reading is not None:
        lines.append(f"  {rule.threshold}-trade reading {fresh.reading.status} "
                     f"avg={fresh.reading.average_r}")
    elif fresh.reading_unknown is not None:
        lines.append(f"  {rule.threshold}-trade reading UNKNOWN")
    if fresh.first_breach is not None:
        lines.append(f"  first breach n={fresh.first_breach.n} plan={fresh.first_breach.plan_id} "
                     f"avg={fresh.first_breach.average_r}")
    if fresh.first_gap is not None:
        lines.append(f"  first gap at {fresh.first_gap.position} plan={fresh.first_gap.plan_id} "
                     f"{', '.join(fresh.first_gap.reasons)}; missing "
                     f"{len(fresh.first_gap.missing_plan_ids)}")
    return lines


def _kill_report(run: ck.QueryRunner) -> list[str]:
    """The kill activations and the breach records each one carries or links (K3-8)."""
    lines = ["", "Kill activations:"]
    rows = run(KILL_EVENT_SQL, {})
    if not rows:
        lines.append("  none")
    for row in rows:
        data = _json(row["event_data"]) or {}
        if row["action"] == ck.KILL_BREACH_LINKED_AUDIT_ACTION:
            lines.append(
                f"  {data.get('rule')} breach {data.get('breach_record_id')} "
                f"(n={data.get('triggering_trade_count')}, avg={data.get('average_r')}) "
                f"LINKED to kill {data.get('kill_activation_event_id')}; no activation "
                "appended")
            continue
        records = data.get("breach_records") or (
            [data] if data.get("breach_record_id") else [])
        lines.append(
            f"  {row['action']} activation {row['activation_event_id']} at "
            f"{_iso(row['occurred_at'])} codes {', '.join(_json(row['reason_codes']) or ())}")
        for record in records:
            lines.append(f"    {record.get('rule')} breach {record.get('breach_record_id')} "
                         f"n={record.get('triggering_trade_count')} "
                         f"avg={record.get('average_r')}")
    return lines


def _entry_report(run: ck.QueryRunner) -> list[str]:
    lines = ["", "Outstanding entries (A4a):"]
    kills = run(KILL_EVENT_SQL, {})
    recorded = [row for row in kills if row["action"] == ck.KILL_RECORDED_AUDIT_ACTION]
    if not recorded:
        lines.append("  no kill recorded")
        return lines
    kill = recorded[0]
    data = _json(kill["event_data"]) or {}
    snapshot = data.get("outstanding_entries_at_detection") or {}
    detected_at = kill["occurred_at"]
    lines.append(f"  kill row {kill['activation_event_id']} at {_iso(detected_at)}")
    lines.append(f"  at detection: {snapshot.get('count')} {snapshot.get('by_class')} "
                 "(a detection snapshot; it does not establish the eventual late-fill count)")
    unresolved = ck.outstanding_entries(
        run, strategy_version_id=data.get("active_strategy_version_id"),
    )
    lines.append(f"  unresolved now: {unresolved['count']} {unresolved['by_class']}")
    for entry in unresolved["entries"]:
        lines.append(f"    intent {entry['order_intent_id']} plan {entry['trade_plan_id']} "
                     f"{entry['entry_class']} ({entry['execution_state']}, "
                     f"{entry['latest_attempt_event']})")
    fills = run(ck.LATER_ENTRY_FILLS_SQL, {"detected_at": detected_at})
    lines.append(f"  entry fills observed after detection: {len(fills)}")
    for fill in fills:
        lines.append(f"    fill {fill['fill_id']} intent {fill['order_intent_id']} "
                     f"qty {fill['quantity']} @ {fill['price']} executed_at "
                     f"{_iso(fill['executed_at'])} observed_at {_iso(fill['observed_at'])}")
    ids = [entry["order_intent_id"] for entry in snapshot.get("entries") or ()]
    if ids:
        lines.append("  terminal state of the entries outstanding at detection:")
        for row in run(ck.ENTRY_TERMINAL_AT_SQL, {"intent_ids": json.dumps(ids)}):
            lines.append(f"    intent {row['order_intent_id']} latest {row['latest_state']} "
                         f"terminal_at {_iso(row['terminal_at'])}")
    return lines


def _json(value: object) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def _iso(value: object) -> str:
    if value is None:
        return "not known yet"
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat()
    return str(value)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--database-url")
    source.add_argument("--psql-command")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    cleanup: Any = None
    if args.database_url:
        run, cleanup = sqlalchemy_runner(args.database_url)
    else:
        run = psql_runner(args.psql_command)
    try:
        text_out = render(run, now=datetime.now(UTC))
    finally:
        if cleanup is not None:
            connection, engine = cleanup
            connection.rollback()
            connection.close()
            engine.dispose()
    if args.output:
        args.output.write_text(text_out)
    else:
        sys.stdout.write(text_out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
