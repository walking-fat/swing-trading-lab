"""Read-only, dated learning records; saved evidence is not a paid-call ledger."""

from datetime import UTC, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.orm import Session

_NY = ZoneInfo("America/New_York")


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
    facts = session.execute(text(_ACTIVITY_SQL), params).scalar_one()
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
        "cancellation_floor_experiment": {
            "status": "NOT_IMPLEMENTED",
            "scope": "paired pullback-low versus initial-stop cancellation research",
            "capture_active": False,
        },
    }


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
