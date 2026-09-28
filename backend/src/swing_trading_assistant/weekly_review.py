"""Bounded weekly research context from existing, dated Paper evidence only."""

from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.orm import Session

from swing_trading_assistant.learning_activity import collect_learning_activity

_NY = ZoneInfo("America/New_York")


def weekly_calendar_status(
    *, signal_session: date, as_of: datetime, sessions: list[dict[str, Any]],
    receipt: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """A stored later session disproves finality; missing dates do not prove holidays."""
    monday = signal_session - timedelta(days=signal_session.weekday())
    sunday = monday + timedelta(days=6)
    week = [row for row in sessions if monday <= row["session_date"] <= sunday]
    if any(row["session_date"] > signal_session for row in week):
        return None
    current = next((row for row in week if row["session_date"] == signal_session), None)
    if current is None or current["close_at"] > as_of:
        return {"status": "UNAVAILABLE", "reason": "SIGNAL_SESSION_CLOSE_UNVERIFIED"}
    expected = None
    if receipt is not None:
        try:
            if (receipt["complete"] is True and receipt["source"] == "alpaca"
                    and receipt["calendar_version"] == "alpaca-v2"
                    and date.fromisoformat(receipt["requested_start"]) <= monday
                    and date.fromisoformat(receipt["requested_end"]) >= sunday):
                captured = receipt["sessions"]
                dates = [date.fromisoformat(row["session_date"]) for row in captured]
                if len(set(dates)) != len(dates):
                    raise ValueError("duplicate calendar dates")
                expected = sorted(day for day in dates if monday <= day <= sunday)
                by_date = {row["session_date"]: row for row in week}
                for row in captured:
                    day = date.fromisoformat(row["session_date"])
                    if day in expected and (
                        day not in by_date
                        or datetime.fromisoformat(row["open_at"]) != by_date[day]["open_at"]
                        or datetime.fromisoformat(row["close_at"]) != by_date[day]["close_at"]
                    ):
                        raise ValueError("calendar receipt does not match stored session")
                if not expected or expected[-1] != signal_session:
                    return None
        except (KeyError, TypeError, ValueError):
            expected = None
    # A verified Friday close is final in the exchange's Monday-Friday week.
    if expected is None and signal_session.weekday() != 4:
        return {"status": "UNAVAILABLE", "reason": "CALENDAR_RANGE_COVERAGE_UNKNOWN"}
    return {
        "status": "ELIGIBLE", "reason": "FINAL_TRADING_SESSION_CLOSED",
        "expected_sessions": None if expected is None else [day.isoformat() for day in expected],
        "stored_sessions": [row["session_date"].isoformat() for row in week],
        "calendar_coverage": "COMPLETE_RECEIPT" if expected is not None else "FRIDAY_ONLY",
    }


def collect_weekly_review(
    session: Session, *, signal_session: date, as_of: datetime,
    strategy_id: str, strategy_version: str,
) -> dict[str, Any] | None:
    if as_of.tzinfo is None or as_of.utcoffset() is None:
        raise ValueError("as_of must be timezone-aware")
    monday = signal_session - timedelta(days=signal_session.weekday())
    sunday = monday + timedelta(days=6)
    params = dict(signal_session=signal_session, as_of=as_of, monday=monday, sunday=sunday,
                  week_start=datetime.combine(monday, time.min, _NY).astimezone(UTC),
                  strategy_id=strategy_id, strategy_version=strategy_version)
    calendar = [dict(row) for row in session.execute(text("""
        SELECT session_date,open_at,close_at FROM market_sessions
        WHERE session_date BETWEEN :monday AND :sunday AND ingested_at<=:as_of
        ORDER BY session_date
    """), params).mappings()]
    receipt = session.execute(text("""
        SELECT event_data FROM audit_events WHERE action='MARKET_CALENDAR_RANGE_CAPTURED'
          AND occurred_at<=:as_of
          AND event_data->>'requested_start'<=CAST(:monday AS text)
          AND event_data->>'requested_end'>=CAST(:sunday AS text)
        ORDER BY occurred_at DESC,id DESC LIMIT 1
    """), params).scalar_one_or_none()
    cadence = weekly_calendar_status(signal_session=signal_session, as_of=as_of,
                                     sessions=calendar, receipt=receipt)
    if cadence is None:
        return None
    if (cadence.get("reason") == "CALENDAR_RANGE_COVERAGE_UNKNOWN"
            and signal_session.weekday() != 4):
        return None  # Ordinary daily path, never invent a holiday weekly trigger.
    # No old-week backfill merely because a report/model version changed.
    if as_of.astimezone(_NY).date() > sunday:
        return {"cadence": {"status": "UNAVAILABLE", "reason": "WEEKLY_BACKFILL_DISABLED"}}
    if cadence["status"] != "ELIGIBLE":
        return {"cadence": cadence}
    facts: dict[str, Any] = session.execute(text(_WEEKLY_SQL), params).scalar_one()
    # Reuse strict existing arithmetic; lazy import avoids the advisor's collector import cycle.
    from swing_trading_assistant.advisor import _paper_performance_facts

    performance = _paper_performance_facts(
        [dict(row) for row in session.execute(text(_PERFORMANCE_SQL), params).mappings()])
    for key in ("complete_trades", "incomplete_executed_trades", "non_executed_closed_plans"):
        performance.pop(key, None)
    performance["scope"] = "current_version_lifecycles_closed_during_week"
    performance["marked_unrealized_pnl"] = None
    performance["costs"] = None
    performance["net_realized_pnl"] = None
    performance["unknown_reason"] = "No verified week-end marking or attributable fee ledger"
    observed = facts.pop("current_version_observed_sessions")
    expected = cadence["expected_sessions"]
    return {
        "schema_version": "weekly-review-v1", "cadence": cadence,
        "as_of": as_of.astimezone(UTC).isoformat(), "week_start": monday.isoformat(),
        "signal_session": signal_session.isoformat(), "strategy_id": strategy_id,
        "strategy_version": strategy_version, **facts,
        "observed_evaluation_sessions": observed,
        "missing_evaluation_sessions": (
            None if expected is None else sorted(set(expected)-set(observed))),
        "performance": performance,
        "learning_activity": collect_learning_activity(session, as_of=as_of,
            strategy_id=strategy_id, strategy_version=strategy_version),
        "interpretation": [
            "Signal cohorts use signal_session; executions use executed_at in New York week.",
            "Versions are separate; evaluation presence does not prove full universe coverage.",
            "Overlapping rejection reasons are not causal missed-trade counts.",
            "Operational-versus-rule missed opportunities remain unknown without paired evidence.",
            "KEEP/CHANGE/INCONCLUSIVE are research dispositions, never execution authority.",
        ],
        "sources": ["market_sessions", "audit_events", "strategy_evaluations",
                    "paper_fill_observations", "paper_exit_events", "advisor_reports",
                    "paper_execution_starvation_assessments"],
    }


_WEEKLY_SQL = """
WITH evaluations AS (
 SELECT e.*,v.version FROM strategy_evaluations e
 JOIN strategy_versions v ON v.id=e.strategy_version_id
 WHERE v.strategy_id=:strategy_id AND e.signal_session BETWEEN :monday AND :signal_session
   AND e.created_at<=:as_of
), all_cohorts AS (
 SELECT signal_session,version,status,count(*) AS count FROM evaluations
 GROUP BY signal_session,version,status
), cohorts AS (
 SELECT * FROM all_cohorts ORDER BY signal_session,version,status LIMIT 100
), all_rejections AS (
 SELECT version,reason,count(DISTINCT e.id) AS count FROM evaluations e
 CROSS JOIN LATERAL jsonb_array_elements_text(e.rejection_reasons) reason
 GROUP BY version,reason
), rejections AS (
 SELECT * FROM all_rejections ORDER BY count DESC,version,reason LIMIT 15
), fills AS (
 SELECT f.id,v.version,i.purpose FROM paper_fill_observations f
 JOIN order_intents i ON i.id=f.order_intent_id JOIN trade_plans p ON p.id=i.trade_plan_id
 JOIN signals s ON s.id=p.signal_id JOIN strategy_versions v ON v.id=s.strategy_version_id
 WHERE v.strategy_id=:strategy_id AND p.portfolio='CHAMPION_PAPER'
 AND f.executed_at>=:week_start AND f.executed_at<=:as_of AND f.observed_at<=:as_of
), all_executions AS (
 SELECT version,purpose,count(*) AS observed_fill_count FROM fills
 GROUP BY version,purpose
), executions AS (
 SELECT * FROM all_executions ORDER BY version,purpose LIMIT 40
)
SELECT jsonb_build_object(
 'current_version_observed_sessions',COALESCE((SELECT jsonb_agg(day ORDER BY day) FROM (
   SELECT DISTINCT signal_session AS day FROM evaluations WHERE version=:strategy_version
 ) days),'[]'::jsonb),
 'group_coverage',jsonb_build_object(
   'signal_cohort_groups',(SELECT count(*) FROM all_cohorts),
   'signal_cohorts_truncated',(SELECT count(*)>100 FROM all_cohorts),
   'rejection_groups',(SELECT count(*) FROM all_rejections),
   'rejection_groups_truncated',(SELECT count(*)>15 FROM all_rejections),
   'execution_groups',(SELECT count(*) FROM all_executions),
   'execution_groups_truncated',(SELECT count(*)>40 FROM all_executions)),
 'universe_release_group_count',(SELECT count(*) FROM paper_universe_releases
   WHERE signal_session BETWEEN :monday AND :signal_session AND created_at<=:as_of),
 'universe_releases_truncated',(SELECT count(*)>20 FROM paper_universe_releases
   WHERE signal_session BETWEEN :monday AND :signal_session AND created_at<=:as_of),
 'signal_cohorts',COALESCE((SELECT jsonb_agg(to_jsonb(c)) FROM cohorts c),'[]'::jsonb),
 'overlapping_rejection_reasons',COALESCE(
   (SELECT jsonb_agg(to_jsonb(r)) FROM rejections r),'[]'::jsonb),
 'execution_date_fills',COALESCE((SELECT jsonb_agg(to_jsonb(f)) FROM executions f),'[]'::jsonb),
 'universe_release_coverage',COALESCE((SELECT jsonb_agg(value) FROM (
   SELECT jsonb_build_object('signal_session',signal_session,'policy_version',policy_version,
    'core_count',core_count,'dynamic_count',dynamic_count,'target_size',target_size,
    'complete',complete,'operational_usable',operational_usable,'created_at',created_at,
    'decision_hash',decision_hash) AS value
   FROM paper_universe_releases WHERE signal_session BETWEEN :monday AND :signal_session
    AND created_at<=:as_of ORDER BY signal_session,policy_version LIMIT 20
 ) releases),'[]'::jsonb),
 'latest_execution_coverage',(SELECT jsonb_build_object('status',status,
     'reason_codes',reason_codes,'window_ended_on',window_ended_on,'created_at',created_at)
   FROM paper_execution_starvation_assessments WHERE strategy_id=:strategy_id
   AND strategy_version=:strategy_version AND created_at<=:as_of
   AND window_ended_on<=:signal_session ORDER BY created_at DESC,id DESC LIMIT 1),
 'prior_reports',COALESCE((SELECT jsonb_agg(value) FROM (
   SELECT jsonb_build_object('id',id,'signal_session',signal_session,
     'strategy_version',strategy_version,'as_of',as_of,
     'executive_summary',left(COALESCE(report->>'executive_summary',''),600),
     'strategy_observations',left(COALESCE(report->>'strategy_observations',''),600),
     'next_review_actions',left(COALESCE(report->>'next_review_actions',''),600),
     'weekly_critique',left(COALESCE(report->>'weekly_critique',''),600),
     'prose_excerpt_limit_characters',600) AS value
   FROM advisor_reports WHERE strategy_id=:strategy_id
   AND signal_session BETWEEN :monday AND :signal_session
   AND created_at<=:as_of AND as_of<=:as_of
   ORDER BY signal_session DESC,created_at DESC,id DESC LIMIT 3) prior),'[]'::jsonb))
"""

_PERFORMANCE_SQL = """
SELECT p.id AS trade_plan_id,instrument.symbol,s.signal_session,p.initial_stop,
 closed.closed_at AS lifecycle_closed_at,f.id AS fill_id,f.broker,f.quantity,
 f.price,f.executed_at,i.purpose
FROM trade_plans p JOIN signals s ON s.id=p.signal_id
JOIN instruments instrument ON instrument.id=s.instrument_id
JOIN strategy_versions v ON v.id=s.strategy_version_id
JOIN LATERAL (SELECT min(occurred_at) AS closed_at FROM paper_exit_events
 WHERE trade_plan_id=p.id AND phase='CLOSED' AND occurred_at<=:as_of) closed
 ON closed.closed_at>=:week_start
LEFT JOIN order_intents i ON i.trade_plan_id=p.id
LEFT JOIN paper_fill_observations f ON f.order_intent_id=i.id
 AND f.executed_at<=:as_of AND f.observed_at<=:as_of
WHERE p.portfolio='CHAMPION_PAPER' AND v.strategy_id=:strategy_id
 AND v.version=:strategy_version
ORDER BY p.id,f.executed_at,f.id
"""
