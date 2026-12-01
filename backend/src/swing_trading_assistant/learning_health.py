"""Deterministic non-executing research eligibility and bounded attempt memory."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from swing_trading_assistant.paper_universe_coverage import (
    SUPPORTED_UNIVERSE_POLICIES_SQL,
    WIDE_UNIVERSE_POLICY,
)

MIN_HISTORY_SYMBOLS = 50
# Weekly research cycle (docs/18 T5): up to 3 hypothesis attempts per
# America/New_York ISO week, independent of the Paper closed-trade count.
RESEARCH_WEEKLY_ATTEMPTS = 3


# A session's population is complete when its release is a full research
# population of its own policy (legacy: all 100 members; W-34 wide: the
# snapshot's complete-release rule, so a short wide pool can count) and every
# member was evaluated without quarantine.
COHORT_COMPLETENESS_SQL = f"""
release.id IS NOT NULL
                                 AND release.complete = true
                                 AND ((release.target_size = 100
                                       AND release.core_count + release.dynamic_count =
                                           release.target_size
                                       AND (release.policy_version =
                                            'paper-research-dynamic-100-v1'
                                            OR (release.operational_usable = true
                                                AND release.selection_snapshot->
                                                  'nomination_coverage_complete' = 'true'::jsonb
                                                AND release.selection_snapshot->
                                                  'selection_processing_complete' = 'true'::jsonb
                                                AND release.selection_snapshot->
                                                  'unavailable_nominations' = '[]'::jsonb)))
                                      OR (release.policy_version = '{WIDE_UNIVERSE_POLICY}'
                                          AND release.target_size = 300
                                          AND release.operational_usable = true
                                          AND release.core_count + release.dynamic_count <=
                                              release.target_size
                                          AND release.selection_snapshot->
                                            'research_population_complete' = 'true'::jsonb
                                          AND release.selection_snapshot->
                                            'nomination_coverage_complete' = 'true'::jsonb))
                                 AND release.paper_authority = true
                                 AND release.live_authority = false
                                 AND coverage.member_count =
                                     release.core_count + release.dynamic_count
                                 AND coverage.unique_member_count =
                                     release.core_count + release.dynamic_count
                                 AND coverage.evaluation_count =
                                     release.core_count + release.dynamic_count
                                 AND coverage.member_sets_match
                                 AND coverage.quarantined_evaluations = 0
"""
# Every release policy a session may have been released under.
RELEASE_POLICIES_SQL = SUPPORTED_UNIVERSE_POLICIES_SQL


def collect_research_budget(
    session: Session,
    *,
    strategy_id: str,
    strategy_version: str,
    signal_session: date,
    as_of: datetime,
    evidence_as_of: datetime | None = None,
) -> dict[str, Any]:
    return dict(
        session.execute(
            text(f"""
    WITH sessions AS (
      SELECT session_date FROM market_sessions
      WHERE session_date<=:signal_session AND close_at<=:as_of
      ORDER BY session_date DESC LIMIT 20
    ), cohorts AS (
      SELECT recent.session_date, {COHORT_COMPLETENESS_SQL} AS population_complete
      FROM (SELECT session_date FROM sessions ORDER BY session_date DESC LIMIT 5) recent
      LEFT JOIN LATERAL (
        SELECT * FROM paper_universe_releases r
        WHERE r.signal_session=recent.session_date AND r.created_at<=:evidence_as_of
          AND r.policy_version IN ({RELEASE_POLICIES_SQL})
        ORDER BY r.created_at DESC,r.id DESC LIMIT 1
      ) release ON true
      LEFT JOIN LATERAL (
        WITH members AS (
          SELECT jsonb_array_elements_text(release.selection_snapshot->'core_symbols') AS symbol
          UNION ALL
          SELECT member->>'symbol' FROM
            jsonb_array_elements(release.selection_snapshot->'dynamic_members') member
        ), evaluated AS (
          SELECT i.symbol,e.status FROM strategy_evaluations e
          JOIN strategy_versions v ON v.id=e.strategy_version_id
          JOIN instruments i ON i.id=e.instrument_id
          WHERE v.strategy_id=:strategy_id AND v.version=:strategy_version
            AND e.signal_session=recent.session_date AND e.created_at<=:evidence_as_of
        )
        SELECT (SELECT count(*) FROM members) AS member_count,
          (SELECT count(DISTINCT symbol) FROM members) AS unique_member_count,
          (SELECT count(*) FROM evaluated) AS evaluation_count,
          NOT EXISTS ((SELECT symbol FROM members EXCEPT SELECT symbol FROM evaluated)
            UNION ALL (SELECT symbol FROM evaluated EXCEPT SELECT symbol FROM members))
            AS member_sets_match,
          (SELECT count(*) FROM evaluated WHERE status='QUARANTINED') AS quarantined_evaluations
      ) coverage ON true
    ), attempts AS (
      SELECT event.occurred_at, report.signal_session
      FROM audit_events event JOIN advisor_reports report ON report.id=event.entity_id
      WHERE event.action='STRATEGY_RESEARCH_ATTEMPT_RESERVED'
        AND report.strategy_id=:strategy_id AND report.strategy_version=:strategy_version
        AND event.occurred_at<=:as_of
    ), history AS (
      SELECT bar.instrument_id FROM daily_bars bar
      JOIN universe_memberships member ON member.instrument_id=bar.instrument_id
      WHERE member.universe='CORE' AND member.review_status='ACTIVE'
        AND member.effective_through IS NULL AND bar.quality_status='VALID'
        AND bar.is_complete=true AND bar.session_date<=:signal_session
        AND bar.ingested_at<=:evidence_as_of AND bar.provider_timestamp<=:evidence_as_of
      GROUP BY bar.instrument_id HAVING count(DISTINCT bar.session_date)>=252
    )
    SELECT (SELECT count(*) FROM history) AS history_symbols,
      (SELECT count(*) FROM cohorts WHERE population_complete)
        AS complete_recent_sessions,
      (SELECT count(*) FROM attempts WHERE signal_session IN
         (SELECT session_date FROM sessions)) AS recent_attempts,
      CASE WHEN NOT EXISTS(SELECT 1 FROM attempts) THEN 5 ELSE
        (SELECT count(*) FROM market_sessions WHERE session_date<=:signal_session
          AND close_at<=:as_of AND session_date>(SELECT max(signal_session) FROM attempts))
      END AS sessions_since_attempt,
      (SELECT max(occurred_at) FROM attempts) AS last_attempt_at,
      (SELECT count(*) FROM attempts WHERE
         date_trunc('week', occurred_at AT TIME ZONE 'America/New_York') =
         date_trunc('week', CAST(:as_of AS timestamptz) AT TIME ZONE 'America/New_York'))
        AS attempts_this_week
    """),
            dict(
                strategy_id=strategy_id,
                strategy_version=strategy_version,
                signal_session=signal_session,
                as_of=as_of,
                evidence_as_of=evidence_as_of or as_of,
            ),
        )
        .mappings()
        .one()
    )


def assess_learning_health(
    *,
    strategy_id: str,
    strategy_version: str,
    as_of: datetime,
    population_complete: bool,
    sample_sufficient: bool,
    budget: Mapping[str, Any],
    incomplete_trades: int = 0,
) -> dict[str, Any]:
    reasons: list[str] = []
    conditions: list[str] = []
    if not population_complete:
        reasons.append("CURRENT_POPULATION_INCOMPLETE")
        conditions.append("A complete current-strategy signal cohort without quarantine.")
    if int(budget.get("complete_recent_sessions", 0)) < 5:
        reasons.append("RESEARCH_COHORT_WINDOW_INCOMPLETE")
        conditions.append("Five complete recent current-strategy cohorts without quarantine.")
    if int(budget["history_symbols"]) < MIN_HISTORY_SYMBOLS:
        reasons.append("REPLAY_HISTORY_INSUFFICIENT")
        conditions.append("At least 50 core symbols with 252 completed bars known at cutoff.")
    if int(budget.get("attempts_this_week", 0)) >= RESEARCH_WEEKLY_ATTEMPTS:
        reasons.append("RESEARCH_WEEKLY_CYCLE_COMPLETE")
        conditions.append("Next weekly research cycle (Monday, America/New_York).")
    eligible = not reasons
    return {
        "schema_version": "learning-health-v1",
        "strategy_id": strategy_id,
        "strategy_version": strategy_version,
        "as_of": as_of.isoformat(),
        "status": "PREREQUISITES_READY" if eligible else "WAITING",
        "eligibility_scope": "BOUNDED_RESEARCH_PREREQUISITES_ONLY",
        "research_cadence": {
            "cycle": "WEEKLY_AMERICA_NEW_YORK",
            "attempts_per_cycle": RESEARCH_WEEKLY_ATTEMPTS,
            "closed_trade_gate": "PROMOTION_ONLY",
        },
        "prerequisite_research_eligible": eligible,
        "authoritative_gate_status": "REQUIRES_GOVERNOR_AND_ATOMIC_ATTEMPT_RESERVATION",
        "incomplete_executed_trades": incomplete_trades,
        "data_quality_warnings": (
            ["EXECUTED_TRADE_EVIDENCE_INCOMPLETE"] if incomplete_trades else []
        ),
        "diagnostic_eligible": True,
        "research_eligible": False,
        "promotion_sample_eligible": sample_sufficient,
        "promotion_eligible": False,
        "promotion_reason": "DETERMINISTIC_TRIAL_AND_PROSPECTIVE_QUALIFICATION_REQUIRED",
        "reason_codes": reasons,
        "wait_reasons": reasons,
        "next_conditions": conditions,
        "next_condition": " ".join(conditions)
        if conditions
        else (
            "Governor must validate activity/source and reserve shared model budget "
            "before one proposal."
        ),
        "budget": {
            key: value.isoformat() if isinstance(value, datetime) else value
            for key, value in budget.items()
        },
        "paper_authority": False,
        "live_authority": False,
        "limits": [
            "252 bars include warmup, not 252 tradable sessions.",
            "Historical universe membership and revised bars are not point-in-time proof.",
            "Sample eligibility alone cannot authorize promotion.",
        ],
    }


LEARNING_STAGE_KEYS = (
    "last_analysis_at", "last_hypothesis_at", "last_trial_at",
    "last_shadow_program_at", "last_shadow_assessment_at", "last_promotion_at",
    "last_rollback_or_freeze_at",
)


def collect_learning_stages(session: Session, *, as_of: datetime) -> dict[str, str | None]:
    """Timestamps of the last completed learning-loop stage (digest-readable)."""
    row = session.execute(
        text("""
    SELECT
      (SELECT max(created_at) FROM advisor_reports WHERE created_at<=:as_of)
        AS last_analysis_at,
      (SELECT max(created_at) FROM strategy_hypotheses WHERE created_at<=:as_of)
        AS last_hypothesis_at,
      (SELECT max(created_at) FROM strategy_trials WHERE created_at<=:as_of)
        AS last_trial_at,
      (SELECT max(created_at) FROM paper_shadow_challenger_programs WHERE created_at<=:as_of)
        AS last_shadow_program_at,
      (SELECT max(created_at) FROM paper_shadow_challenger_assessments
        WHERE created_at<=:as_of) AS last_shadow_assessment_at,
      (SELECT max(occurred_at) FROM paper_strategy_activation_events
        WHERE action='PROMOTED' AND occurred_at<=:as_of) AS last_promotion_at,
      (SELECT max(occurred_at) FROM paper_strategy_activation_events
        WHERE action IN ('ROLLED_BACK','FROZEN') AND occurred_at<=:as_of)
        AS last_rollback_or_freeze_at
    """),
        {"as_of": as_of},
    ).mappings().one()
    return {
        key: (None if row[key] is None else row[key].isoformat()) for key in LEARNING_STAGE_KEYS
    }
