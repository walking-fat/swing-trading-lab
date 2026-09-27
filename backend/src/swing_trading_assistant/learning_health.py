"""Deterministic non-executing research eligibility and bounded attempt memory."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

MIN_HISTORY_SYMBOLS = 50
RESEARCH_SESSION_GAP = 5
RESEARCH_WINDOW_SESSIONS = 20
RESEARCH_WINDOW_ATTEMPTS = 3


def collect_research_budget(
    session: Session,
    *,
    strategy_id: str,
    strategy_version: str,
    signal_session: date,
    as_of: datetime,
) -> dict[str, Any]:
    return dict(
        session.execute(
            text("""
    WITH sessions AS (
      SELECT session_date FROM market_sessions
      WHERE session_date<=:signal_session AND close_at<=:as_of
      ORDER BY session_date DESC LIMIT 20
    ), cohorts AS (
      SELECT s.session_date,
        (SELECT count(*) FROM strategy_evaluations e JOIN strategy_versions v
          ON v.id=e.strategy_version_id WHERE v.strategy_id=:strategy_id
          AND v.version=:strategy_version AND e.signal_session=s.session_date
          AND e.created_at<=:as_of) AS evaluations,
        NOT EXISTS(SELECT 1 FROM strategy_evaluations e JOIN strategy_versions v
          ON v.id=e.strategy_version_id WHERE v.strategy_id=:strategy_id
          AND v.version=:strategy_version AND e.signal_session=s.session_date
          AND e.status='QUARANTINED') AS no_quarantine,
        COALESCE((SELECT r.complete AND r.paper_authority AND NOT r.live_authority
          AND r.target_size=100 AND r.core_count+r.dynamic_count=100
          AND (r.policy_version='paper-research-dynamic-100-v1' OR
            (r.operational_usable
             AND r.selection_snapshot->'nomination_coverage_complete'='true'::jsonb
             AND r.selection_snapshot->'selection_processing_complete'='true'::jsonb
             AND r.selection_snapshot->'unavailable_nominations'='[]'::jsonb))
          FROM paper_universe_releases r WHERE r.signal_session=s.session_date
            AND r.created_at<=:as_of
          ORDER BY r.created_at DESC,r.id DESC LIMIT 1),false) AS release_complete
      FROM (SELECT session_date FROM sessions ORDER BY session_date DESC LIMIT 5) s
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
        AND bar.ingested_at<=:as_of AND bar.provider_timestamp<=:as_of
      GROUP BY bar.instrument_id HAVING count(DISTINCT bar.session_date)>=252
    )
    SELECT (SELECT count(*) FROM history) AS history_symbols,
      (SELECT count(*) FROM cohorts WHERE evaluations=100 AND no_quarantine AND release_complete)
        AS complete_recent_sessions,
      (SELECT count(*) FROM attempts WHERE signal_session IN
         (SELECT session_date FROM sessions)) AS recent_attempts,
      CASE WHEN NOT EXISTS(SELECT 1 FROM attempts) THEN 5 ELSE
        (SELECT count(*) FROM market_sessions WHERE session_date<=:signal_session
          AND close_at<=:as_of AND session_date>(SELECT max(signal_session) FROM attempts))
      END AS sessions_since_attempt,
      (SELECT max(occurred_at) FROM attempts) AS last_attempt_at
    """),
            dict(
                strategy_id=strategy_id,
                strategy_version=strategy_version,
                signal_session=signal_session,
                as_of=as_of,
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
    if incomplete_trades:
        reasons.append("EXECUTED_TRADE_EVIDENCE_INCOMPLETE")
        conditions.append("Reconcile incomplete executed-trade evidence.")
    if int(budget["history_symbols"]) < MIN_HISTORY_SYMBOLS:
        reasons.append("REPLAY_HISTORY_INSUFFICIENT")
        conditions.append("At least 50 core symbols with 252 completed bars known at cutoff.")
    if int(budget["recent_attempts"]) >= RESEARCH_WINDOW_ATTEMPTS:
        reasons.append("RESEARCH_WINDOW_BUDGET_EXHAUSTED")
        conditions.append("Fewer than 3 reserved attempts in the last 20 closed sessions.")
    if int(budget["sessions_since_attempt"]) < RESEARCH_SESSION_GAP:
        reasons.append("RESEARCH_NEW_EVIDENCE_WAIT")
        conditions.append("At least 5 new closed sessions after the previous research attempt.")
    eligible = not reasons
    return {
        "schema_version": "learning-health-v1",
        "strategy_id": strategy_id,
        "strategy_version": strategy_version,
        "as_of": as_of.isoformat(),
        "status": "RESEARCH_READY" if eligible else "WAITING",
        "diagnostic_eligible": True,
        "research_eligible": eligible,
        "promotion_sample_eligible": sample_sufficient,
        "promotion_eligible": False,
        "promotion_reason": "DETERMINISTIC_TRIAL_AND_PROSPECTIVE_QUALIFICATION_REQUIRED",
        "reason_codes": reasons,
        "wait_reasons": reasons,
        "next_conditions": conditions,
        "next_condition": " ".join(conditions)
        if conditions
        else "One bounded non-executing replay proposal.",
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
