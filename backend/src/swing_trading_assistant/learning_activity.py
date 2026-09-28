"""Read-only, dated learning records; saved evidence is not a paid-call ledger."""

from collections.abc import Mapping
from datetime import UTC, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.orm import Session

_NY = ZoneInfo("America/New_York")


def cancellation_study_lines(value: object) -> tuple[str, ...]:
    """Bounded saved research facts shared by email and the existing report view."""
    if not isinstance(value, Mapping) or value.get("schema_version") != "cancellation-activity-v1":
        return ("Cancellation-floor research: no dated capture summary available.",)
    failure = value.get("latest_runtime_failure")
    failure_lines: tuple[str, ...] = ()
    if isinstance(failure, Mapping):
        reason = failure.get("reason")
        shown = reason if isinstance(reason, str) and 0 < len(reason) <= 100 and all(
            character in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_" for character in reason
        ) else "UNKNOWN"
        failure_lines = (f"Last recorded study runtime failure: {shown}; "
                         "historical global diagnostic, not current health.",)
    if value.get("status") == "NOT_REGISTERED":
        return ("Cancellation-floor research: no registration recorded for this strategy version; "
                "current runtime health is not established.", *failure_lines)
    counts = value.get("counts")
    counts = counts if isinstance(counts, Mapping) else {}

    def count(key: str) -> str:
        number = counts.get(key)
        return str(number) if type(number) is int and 0 <= number <= 10**12 else "UNKNOWN"

    return (
        "Cancellation-floor research — non-executing, not promotion evidence.",
        *failure_lines,
        "Recorded pairs: enrolled=" + count("enrolled_pairs")
        + "; observed=" + count("observed_pairs")
        + "; capacity-skipped plans=" + count("capacity_skipped_plans") + ".",
        "Baseline cancellations=" + count("baseline_canceled")
        + "; additional entry-eligible alternatives=" + count("extra_eligible_alternatives")
        + "; alternative WAIT plans=" + count("alternative_waiting") + ".",
        "Hypothetical fill proxies=" + count("hypothetical_filled_plans")
        + "; unresolved outcomes=" + count("unresolved_plans")
        + "; plans with recorded gaps=" + count("plans_with_gaps") + ".",
        "Counts do not prove continuous coverage or current collector health. "
        "Missing paths remain UNKNOWN; hypothetical fills are not broker executions.",
    )


def collect_learning_activity(
    session: Session, *, as_of: datetime, strategy_id: str, strategy_version: str,
) -> dict[str, Any]:
    """Summarize one version's immutable records known at ``as_of``.

    Week counts use recording time, not trade/signal cohort time. Repeated trials
    of the same hypothesis are attempts, not new independent experiments.
    """
    if as_of.tzinfo is None or as_of.utcoffset() is None:
        raise ValueError("as_of must be timezone-aware")
    local_date = as_of.astimezone(_NY).date()
    monday = local_date - timedelta(days=local_date.weekday())
    week_start = datetime.combine(monday, time.min, _NY).astimezone(UTC)
    params = dict(as_of=as_of, week_start=week_start, local_date=local_date,
                  strategy_id=strategy_id, strategy_version=strategy_version)
    facts: dict[str, Any] = session.execute(text(_ACTIVITY_SQL), params).scalar_one()
    return {
        "schema_version": "learning-activity-v1",
        "as_of": as_of.astimezone(UTC).isoformat(),
        "strategy_id": strategy_id,
        "strategy_version": strategy_version,
        "week_start": week_start.isoformat(),
        "week_timezone": "America/New_York",
        "count_basis": "immutable records first persisted during week through as_of",
        "sources": ["advisor_reports", "strategy_hypotheses", "strategy_trials",
                    "paper_shadow_challenger_programs", "paper_shadow_challenger_assessments"],
        **facts,
        "eligibility": {
            "status": "UNKNOWN", "reason": "ELIGIBILITY_NOT_RECORDED",
            "detail": "Runtime NO_QUALIFIED_HYPOTHESIS_INPUT is not a durable gate diagnosis; "
                      "absence of saved results does not establish the current waiting reason.",
        },
        "paid_call_count": None,
        "limitations": [
            "Saved records do not count failed, suppressed, or uncertain provider attempts.",
            "Persisted replay attempts exclude attempts that produced no durable trial row.",
            "Recorded completion is not a profitability or promotion endorsement.",
        ],
        "cancellation_floor_experiment": collect_cancellation_activity(
            session, as_of=as_of, strategy_id=strategy_id, strategy_version=strategy_version,
        ),
    }


def collect_cancellation_activity(
    session: Session, *, as_of: datetime, strategy_id: str, strategy_version: str,
) -> dict[str, Any]:
    """Recorded study activity, not proof of continuous coverage or runtime health."""
    if as_of.tzinfo is None or as_of.utcoffset() is None:
        raise ValueError("as_of must be timezone-aware")
    facts: dict[str, Any] = session.execute(text(_CANCELLATION_SQL), dict(
        as_of=as_of, strategy_id=strategy_id, strategy_version=strategy_version,
        local_date=as_of.astimezone(_NY).date(),
    )).scalar_one()
    enabled = facts["study_id"] is not None
    return {
        "schema_version": "cancellation-activity-v1", "as_of": as_of.isoformat(),
        "status": "STUDY_REGISTERED" if enabled else "NOT_REGISTERED",
        "registration_recorded": enabled,
        "capture_active": None if enabled else False,
        "scope": "paired pullback-low versus initial-stop cancellation research",
        "paper_authority": False, "live_authority": False,
        "qualification": "NOT_PROMOTION_EVIDENCE", **facts,
        "limitations": [
            "Saved counts do not prove current runtime health or continuous coverage.",
            "Missing price paths and recorded gaps cannot be repaired by later prices.",
            "Entry eligibility is distinct from a hypothetical fill proxy and a broker fill.",
            "Fifteen expected sessions are fixed; unobserved sessions are not excluded.",
        ],
    }


_CANCELLATION_SQL = """
WITH study AS (
 SELECT id,manifest,enabled_at FROM cancellation_study_manifests
 WHERE manifest->>'strategy_id'=:strategy_id AND manifest->>'strategy_version'=:strategy_version
 AND recorded_at<=:as_of AND enabled_at<=:as_of
 AND (manifest->>'frozen_at')::timestamptz<=:as_of
 ORDER BY enabled_at DESC,id DESC LIMIT 1
), plans AS (
 SELECT p.* FROM cancellation_study_plans p JOIN study s ON s.id=p.study_id
 WHERE p.recorded_at<=:as_of AND p.enrolled_at<=:as_of AND p.signal_session<=:local_date
), raw AS (
 SELECT r.* FROM cancellation_study_raw_cycles r JOIN plans p ON p.id=r.plan_id
 WHERE r.recorded_at<=:as_of AND r.cutoff_at<=:as_of
 AND (r.facts->>'received_at')::timestamptz<=:as_of
), latest AS (
 SELECT DISTINCT ON(e.plan_id) e.plan_id,e.lifecycle
 FROM cancellation_study_events e JOIN plans p ON p.id=e.plan_id
 WHERE e.recorded_at<=:as_of AND e.created_at<=:as_of
 ORDER BY e.plan_id,e.sequence DESC
), gaps AS (
 SELECT g.* FROM cancellation_study_gaps g JOIN plans p ON p.id=g.plan_id
 WHERE g.recorded_at<=:as_of AND g.observed_at<=:as_of
), paired_raw AS (
 SELECT p.production_plan_id,r.cutoff_at FROM raw r JOIN plans p ON p.id=r.plan_id
 GROUP BY p.production_plan_id,r.cutoff_at HAVING count(DISTINCT p.cohort)=2
), state AS (
 SELECT p.*,l.lifecycle FROM plans p LEFT JOIN latest l ON l.plan_id=p.id
)
SELECT jsonb_build_object(
 'study_id',(SELECT id FROM study),
 'enabled_at',(SELECT enabled_at FROM study),
 'expected_sessions',COALESCE((SELECT manifest->'expected_sessions' FROM study),'[]'::jsonb),
 'latest_capture_received_at',(SELECT max((facts->>'received_at')::timestamptz) FROM raw),
 'latest_runtime_failure',(SELECT jsonb_build_object(
    'scope','GLOBAL_STUDY_RUNTIME','stage',stage,'reason',reason,
    'observed_at',observed_at,'recorded_at',recorded_at)
   FROM cancellation_study_runtime_failures WHERE recorded_at<=:as_of AND observed_at<=:as_of
   ORDER BY recorded_at DESC,id DESC LIMIT 1),
 'count_basis','persisted records known through as_of; pairs and branch plans are distinct',
 'counts',jsonb_build_object(
  'enrolled_pairs',(SELECT count(*) FROM (
    SELECT production_plan_id FROM plans GROUP BY production_plan_id
    HAVING count(DISTINCT cohort)=2) pairs),
  'observed_pairs',(SELECT count(DISTINCT production_plan_id) FROM paired_raw),
  'observed_branch_plans',(SELECT count(DISTINCT plan_id) FROM raw),
  'capacity_skipped_plans',(SELECT count(DISTINCT plan_id) FROM gaps
                           WHERE reason LIKE '%CAPACITY%'),
  'plans_with_gaps',(SELECT count(DISTINCT plan_id) FROM gaps),
  'baseline_canceled',(SELECT count(*) FROM state
                      WHERE cohort='BASE' AND lifecycle->>'state'='CANCELED'),
  'extra_eligible_alternatives',(SELECT count(*) FROM state a JOIN state b
    ON a.production_plan_id=b.production_plan_id AND a.cohort='CHALLENGER' AND b.cohort='BASE'
    WHERE b.lifecycle->>'state'='CANCELED' AND a.lifecycle->>'entry_decided_at' IS NOT NULL
    AND NOT EXISTS(SELECT 1 FROM gaps g WHERE g.plan_id IN(a.id,b.id))),
  'alternative_waiting',(SELECT count(*) FROM state WHERE cohort='CHALLENGER'
    AND lifecycle->>'state'='WAITING' AND NOT EXISTS(SELECT 1 FROM gaps WHERE plan_id=state.id)
    AND EXISTS(SELECT 1 FROM raw WHERE plan_id=state.id)),
  'hypothetical_filled_plans',(SELECT count(*) FROM state
                             WHERE lifecycle->>'entry_at' IS NOT NULL),
  'unresolved_plans',(SELECT count(*) FROM state
    WHERE lifecycle IS NULL OR lifecycle->>'state' NOT IN('CLOSED','CANCELED')
    OR EXISTS(SELECT 1 FROM gaps WHERE plan_id=state.id))
 ))
"""


_ACTIVITY_SQL = """
WITH reports AS (
  SELECT * FROM advisor_reports
  WHERE strategy_id=:strategy_id AND strategy_version=:strategy_version
    AND created_at<=:as_of AND as_of<=:as_of AND signal_session<=:local_date
), hypotheses AS (
  SELECT h.* FROM strategy_hypotheses h JOIN reports r ON r.id=h.source_report_id
  WHERE h.base_strategy_id=:strategy_id AND h.base_strategy_version=:strategy_version
    AND h.created_at<=:as_of
), trials AS (
  SELECT t.* FROM strategy_trials t JOIN hypotheses h ON h.id=t.hypothesis_id
  WHERE t.created_at<=:as_of AND t.data_cutoff<=:local_date
), programs AS (
  SELECT p.* FROM paper_shadow_challenger_programs p
  JOIN hypotheses h ON h.id=p.hypothesis_id
  JOIN trials t ON t.id=p.source_trial_id
  WHERE p.strategy_id=:strategy_id AND p.base_strategy_version=:strategy_version
    AND p.created_at<=:as_of AND p.frozen_at<=:as_of
), first_terminal AS (
  SELECT a.program_id, min(a.created_at) AS first_recorded_at
  FROM paper_shadow_challenger_assessments a JOIN programs p ON p.id=a.program_id
  WHERE a.created_at<=:as_of AND a.evidence_cutoff<=:as_of
    AND a.complete=true AND a.status IN ('QUALIFIED','REJECTED')
  GROUP BY a.program_id
)
SELECT jsonb_build_object(
 'last_trial_failure', (SELECT jsonb_build_object(
    'recorded_at',event.occurred_at,'evidence',event.event_data)
    FROM audit_events event JOIN hypotheses h ON h.id=event.entity_id
    WHERE event.action='STRATEGY_TRIAL_EVALUATION_FAILED' AND event.occurred_at<=:as_of
    ORDER BY event.occurred_at DESC,event.id DESC LIMIT 1),
 'last_saved_daily_report', (SELECT jsonb_build_object(
    'id',id,'recorded_at',created_at,'evidence_as_of',as_of,
    'signal_session',signal_session,'model',model,'reasoning_effort',reasoning_effort)
    FROM reports ORDER BY created_at DESC,id DESC LIMIT 1),
 'last_saved_hypothesis', (SELECT jsonb_build_object(
    'id',id,'recorded_at',created_at,'model',model,'reasoning_effort',reasoning_effort)
    FROM hypotheses ORDER BY created_at DESC,id DESC LIMIT 1),
 'weekly_counts', jsonb_build_object(
    'new_saved_hypotheses',(SELECT count(*) FROM hypotheses WHERE created_at>=:week_start),
    'unique_hypotheses_replayed',(SELECT count(DISTINCT hypothesis_id) FROM trials
                                 WHERE created_at>=:week_start),
    'persisted_replay_attempts',(SELECT count(*) FROM trials WHERE created_at>=:week_start),
    'terminal_replay_attempts',(SELECT count(*) FROM trials WHERE created_at>=:week_start
                                AND status IN ('QUALIFIED','REJECTED')),
    'new_prospective_programs',(SELECT count(*) FROM programs WHERE created_at>=:week_start),
    'first_completed_prospective_programs',(SELECT count(*) FROM first_terminal
                                            WHERE first_recorded_at>=:week_start)),
 'recent_replay_dispositions', COALESCE((SELECT jsonb_agg(value ORDER BY recorded_at DESC,id DESC)
    FROM (SELECT id,created_at AS recorded_at,jsonb_build_object(
      'id',id,'hypothesis_id',hypothesis_id,'recorded_at',created_at,
      'data_cutoff',data_cutoff,'status',status,
      'reason_codes',jsonb_path_query_array(reason_codes,'$[0 to 9]'),
      'reason_code_count',jsonb_array_length(reason_codes)) AS value
      FROM trials ORDER BY created_at DESC,id DESC LIMIT 5) recent),'[]'::jsonb)
)
"""
