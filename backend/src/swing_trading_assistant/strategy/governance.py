"""Durable hypothesis boundary for autonomous, Paper-only strategy governance."""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from swing_trading_assistant.config import Settings
from swing_trading_assistant.database import build_session_factory
from swing_trading_assistant.learning_health import assess_learning_health, collect_research_budget
from swing_trading_assistant.model_usage import DurableModelUsage
from swing_trading_assistant.strategy.champion_v1 import DEFAULT_PARAMETERS
from swing_trading_assistant.strategy.champion_v1.identity import (
    STRATEGY_ID,
    SUPPORTED_BASELINE_IDENTITIES,
)
from swing_trading_assistant.strategy.hypothesis import (
    HYPOTHESIS_FAMILY,
    HYPOTHESIS_PROMPT_VERSION,
    HypothesisInput,
    OpenAIHypothesisClient,
    StrategyHypothesis,
    tried_parameter_hashes,
)
from swing_trading_assistant.strategy.signal_starvation import (
    EARLY_DIAGNOSTIC_SIGNAL_STARVATION_SESSIONS,
    MINIMUM_SIGNAL_STARVATION_SESSIONS,
    SignalStarvationWindow,
    assess_early_signal_diagnostic,
    assess_paper_strategy_starvation,
)
from swing_trading_assistant.strategy.trials import EVALUATOR_VERSION as TRIAL_EVALUATOR_VERSION
from swing_trading_assistant.token_budget import DurableInputBudget, InputBudgetError

GOVERNANCE_NAMESPACE = uuid.UUID("846458e3-3800-4746-96f4-695458441d70")
BOOTSTRAP_MINIMUM_HISTORY_SYMBOLS = 50


@dataclass(frozen=True, slots=True)
class HypothesisCycleResult:
    status: str
    reason_codes: tuple[str, ...]
    hypothesis_created: bool = False
    hypothesis_hash: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0


class HypothesisClient(Protocol):
    def propose(self, source: HypothesisInput) -> StrategyHypothesis: ...


class HypothesisRepository(Protocol):
    def next_input(self, *, prompt_version: str) -> HypothesisInput | None: ...

    def persist(
        self,
        *,
        source: HypothesisInput,
        hypothesis: StrategyHypothesis,
        reasoning_effort: str,
        prompt_version: str,
        created_at: datetime,
    ) -> bool: ...

    def record_duplicate_parameter_attempt(
        self,
        *,
        source: HypothesisInput,
        hypothesis: StrategyHypothesis,
        prompt_version: str,
        created_at: datetime,
    ) -> None: ...


class PostgresHypothesisRepository:
    def __init__(self, factory: sessionmaker[Session]) -> None:
        self._factory = factory
        self.wait_reasons: tuple[str, ...] = ()

    def next_input(self, *, prompt_version: str) -> HypothesisInput | None:
        self.wait_reasons = ()
        with self._factory() as session:
            row = (
                session.execute(
                    text(
                        """
                    WITH latest_report AS (
                      SELECT report.*
                      FROM advisor_reports report
                      ORDER BY report.signal_session DESC, report.created_at DESC
                      LIMIT 1
                    ),
                    history_coverage AS (
                      SELECT count(*) AS symbols
                      FROM (
                        SELECT instrument.id
                        FROM universe_memberships membership
                        JOIN instruments instrument
                          ON instrument.id = membership.instrument_id
                        JOIN daily_bars bar ON bar.instrument_id = instrument.id
                        WHERE membership.universe = 'CORE'
                          AND membership.review_status = 'ACTIVE'
                          AND membership.effective_through IS NULL
                          AND bar.quality_status = 'VALID'
                          AND bar.is_complete = true
                          AND bar.session_date <= (SELECT signal_session FROM latest_report)
                          AND bar.ingested_at <= (SELECT as_of FROM latest_report)
                          AND bar.provider_timestamp <= (SELECT as_of FROM latest_report)
                        GROUP BY instrument.id
                        HAVING count(DISTINCT bar.session_date) >= 252
                      ) complete_symbol
                    )
                    SELECT report.id AS source_report_id, report.report_hash,
                           report.source_set_hash, report.strategy_id,
                           report.strategy_version, report.report,
                           report.signal_session, report.as_of AS report_as_of,
                           strategy.parameter_hash, parameters.parameters,
                           COALESCE(
                             (report.report->>'sample_sufficient_for_strategy_change')
                               ::boolean,
                             false
                           ) AS elapsed_sample_gate,
                           history_coverage.symbols AS history_symbols,
                           starvation.latest_population_complete,
                           starvation.closed_market_sessions,
                           starvation.fully_evaluated_sessions,
                           starvation.latest_session_matches_report,
                           starvation.candidate_evaluations,
                           starvation.quarantined_evaluations,
                           starvation.published_plans,
                           starvation.early_closed_market_sessions,
                           starvation.early_fully_evaluated_sessions,
                           starvation.early_latest_session_matches_report,
                           starvation.early_candidate_evaluations,
                           starvation.early_quarantined_evaluations,
                           starvation.early_published_plans,
                           EXISTS (
                             SELECT 1
                             FROM audit_events terminal
                             WHERE terminal.action IN (
                                 'STRATEGY_HYPOTHESIS_STORED',
                                 'STRATEGY_HYPOTHESIS_DUPLICATE_SUPPRESSED'
                               )
                               AND terminal.event_data->>'evidence_mode' =
                                   'EARLY_DIAGNOSTIC_REPLAY'
                               AND terminal.event_data->>'base_strategy_id' =
                                   strategy.strategy_id
                               AND terminal.event_data->>'base_strategy_version' =
                                   strategy.version
                               AND terminal.event_data->>'base_parameter_hash' =
                                   strategy.parameter_hash
                           ) AS early_experiment_completed,
                           (SELECT count(*) FROM shadow_candidate_outcomes)
                             AS shadow_outcomes,
                           COALESCE(
                             (
                               SELECT jsonb_agg(
                                 jsonb_build_object(
                                   'parameters', prior.hypothesis->'parameters',
                                   'trial_attempted', trial.id IS NOT NULL,
                                   'trial_status', trial.status,
                                   'trial_reason_codes', trial.reason_codes,
                                   'data_cutoff', trial.data_cutoff
                                 )
                                 ORDER BY (trial.id IS NOT NULL) DESC,
                                          prior.created_at DESC, prior.id DESC
                               )
                               FROM strategy_hypotheses prior
                               LEFT JOIN LATERAL (
                                 SELECT candidate.id, candidate.status,
                                        candidate.reason_codes,
                                        candidate.data_cutoff
                                 FROM strategy_trials candidate
                                 WHERE candidate.hypothesis_id = prior.id
                                   AND candidate.evaluator_version =
                                       :trial_evaluator_version
                                 ORDER BY candidate.data_cutoff DESC,
                                          candidate.created_at DESC,
                                          candidate.id DESC
                                 LIMIT 1
                               ) trial ON true
                               WHERE prior.base_strategy_id = strategy.strategy_id
                                 AND prior.base_strategy_version = strategy.version
                                 AND prior.base_parameter_hash = strategy.parameter_hash
                             ),
                             '[]'::jsonb
                           ) AS prior_parameter_trials
                    FROM latest_report report
                    JOIN strategy_versions strategy
                      ON strategy.strategy_id = report.strategy_id
                     AND strategy.version = report.strategy_version
                    LEFT JOIN strategy_parameter_sets parameters
                      ON parameters.strategy_version_id = strategy.id
                    CROSS JOIN history_coverage
                    CROSS JOIN LATERAL (
                      WITH recent_sessions AS (
                        SELECT session.session_date, session.open_at,
                               session.close_at,
                               row_number() OVER (
                                 ORDER BY session.session_date DESC
                               ) AS recency_ordinal
                        FROM market_sessions session
                        WHERE session.session_date <= report.signal_session
                          AND session.close_at <= report.as_of
                        ORDER BY session.session_date DESC
                        LIMIT :minimum_signal_starvation_sessions
                      ),
                      per_session AS (
                        SELECT recent.session_date, recent.recency_ordinal,
                               release.id IS NOT NULL
                                 AND release.complete = true
                                 AND (release.policy_version =
                                      'paper-research-dynamic-100-v1'
                                      OR (release.operational_usable = true
                                          AND release.selection_snapshot->
                                            'nomination_coverage_complete' = 'true'::jsonb
                                          AND release.selection_snapshot->
                                            'selection_processing_complete' = 'true'::jsonb
                                          AND release.selection_snapshot->
                                            'unavailable_nominations' = '[]'::jsonb))
                                 AND release.paper_authority = true
                                 AND release.live_authority = false
                                 AND release.target_size = 100
                                 AND release.core_count + release.dynamic_count =
                                     release.target_size
                                 AND coverage.member_count = release.target_size
                                 AND coverage.unique_member_count = release.target_size
                                 AND coverage.evaluation_count = release.target_size
                                 AND coverage.member_sets_match
                                 AND coverage.quarantined_evaluations = 0
                               AS population_complete,
                               coverage.candidate_evaluations,
                               coverage.quarantined_evaluations,
                               coverage.published_plans
                        FROM recent_sessions recent
                        LEFT JOIN LATERAL (
                          SELECT * FROM paper_universe_releases
                          WHERE signal_session = recent.session_date
                            AND policy_version IN ('paper-research-dynamic-100-v1',
                                                   'paper-research-dynamic-100-v2')
                          ORDER BY created_at DESC, id DESC LIMIT 1
                        ) release ON true
                        LEFT JOIN LATERAL (
                          WITH members AS (
                            SELECT jsonb_array_elements_text(
                                     release.selection_snapshot->'core_symbols'
                                   ) AS symbol
                            UNION ALL
                            SELECT member->>'symbol'
                            FROM jsonb_array_elements(
                                   release.selection_snapshot->'dynamic_members'
                                 ) member
                          ),
                          evaluated AS (
                            SELECT instrument.symbol, evaluation.status
                            FROM strategy_evaluations evaluation
                            JOIN instruments instrument
                              ON instrument.id = evaluation.instrument_id
                            WHERE evaluation.strategy_version_id = strategy.id
                              AND evaluation.signal_session = recent.session_date
                          )
                          SELECT (SELECT count(*) FROM members) AS member_count,
                                 (SELECT count(DISTINCT symbol) FROM members)
                                   AS unique_member_count,
                                 (SELECT count(*) FROM evaluated)
                                   AS evaluation_count,
                                 NOT EXISTS (
                                   (SELECT symbol FROM members
                                    EXCEPT SELECT symbol FROM evaluated)
                                   UNION ALL
                                   (SELECT symbol FROM evaluated
                                    EXCEPT SELECT symbol FROM members)
                                 ) AS member_sets_match,
                                 (SELECT count(*) FROM evaluated
                                  WHERE status IN ('ACCEPTED', 'CAPACITY_SKIPPED'))
                                   AS candidate_evaluations,
                                 (SELECT count(*) FROM evaluated
                                  WHERE status = 'QUARANTINED')
                                   AS quarantined_evaluations,
                                 (
                                   SELECT count(*)
                                   FROM trade_plans plan
                                   JOIN signals signal ON signal.id = plan.signal_id
                                   WHERE signal.strategy_version_id = strategy.id
                                     AND signal.signal_session = recent.session_date
                                 ) AS published_plans
                        ) coverage ON true
                      )
                      SELECT COALESCE(bool_or(population_complete) FILTER (
                               WHERE recency_ordinal=1),false) AS latest_population_complete,
                             count(*) AS closed_market_sessions,
                             count(*) FILTER (WHERE population_complete)
                               AS fully_evaluated_sessions,
                             COALESCE(
                               max(session_date) = report.signal_session,
                               false
                             ) AS latest_session_matches_report,
                             COALESCE(sum(candidate_evaluations), 0)
                               AS candidate_evaluations,
                             COALESCE(sum(quarantined_evaluations), 0)
                               AS quarantined_evaluations,
                             COALESCE(sum(published_plans), 0)
                               AS published_plans,
                             count(*) FILTER (WHERE recency_ordinal <=
                                                    :early_diagnostic_sessions)
                               AS early_closed_market_sessions,
                             count(*) FILTER (
                               WHERE recency_ordinal <= :early_diagnostic_sessions
                                 AND population_complete
                             ) AS early_fully_evaluated_sessions,
                             COALESCE(
                               max(session_date) FILTER (
                                 WHERE recency_ordinal <= :early_diagnostic_sessions
                               ) = report.signal_session,
                               false
                             ) AS early_latest_session_matches_report,
                             COALESCE(sum(candidate_evaluations) FILTER (
                               WHERE recency_ordinal <= :early_diagnostic_sessions
                             ), 0) AS early_candidate_evaluations,
                             COALESCE(sum(quarantined_evaluations) FILTER (
                               WHERE recency_ordinal <= :early_diagnostic_sessions
                             ), 0) AS early_quarantined_evaluations,
                             COALESCE(sum(published_plans) FILTER (
                               WHERE recency_ordinal <= :early_diagnostic_sessions
                             ), 0) AS early_published_plans
                      FROM per_session
                    ) starvation
                    WHERE NOT EXISTS (
                        SELECT 1 FROM strategy_hypotheses hypothesis
                        WHERE hypothesis.source_report_id = report.id
                      )
                      AND NOT EXISTS (
                        SELECT 1 FROM audit_events event
                        WHERE event.action =
                                'STRATEGY_HYPOTHESIS_DUPLICATE_SUPPRESSED'
                          AND event.entity_type = 'advisor_report'
                          AND event.entity_id = report.id
                          AND event.event_data->>'prompt_version' = :prompt_version
                      )
                    """
                    ),
                    {
                        "prompt_version": prompt_version,
                        "minimum_signal_starvation_sessions": (MINIMUM_SIGNAL_STARVATION_SESSIONS),
                        "early_diagnostic_sessions": (EARLY_DIAGNOSTIC_SIGNAL_STARVATION_SESSIONS),
                        "trial_evaluator_version": TRIAL_EVALUATOR_VERSION,
                    },
                )
                .mappings()
                .one_or_none()
            )
        if row is None:
            self.wait_reasons = ("NO_NEW_UNPROCESSED_ADVISOR_REPORT",)
            return None
        stored_parameters = row["parameters"]
        if stored_parameters is None:
            identity = (
                str(row["strategy_version"]),
                str(row["parameter_hash"]),
            )
            if (
                str(row["strategy_id"]) != STRATEGY_ID
                or identity not in SUPPORTED_BASELINE_IDENTITIES
            ):
                raise RuntimeError("Active strategy parameters are unavailable.")
            parameters = DEFAULT_PARAMETERS
        elif isinstance(stored_parameters, dict):
            parameters = DEFAULT_PARAMETERS.from_mapping(stored_parameters)
        else:
            raise RuntimeError("Stored strategy parameters are invalid.")
        report_value = row["report"]
        if not isinstance(report_value, dict):
            raise RuntimeError("Advisor report evidence is invalid.")
        elapsed_gate = bool(row["elapsed_sample_gate"])
        history_symbols = int(row["history_symbols"])
        starvation = SignalStarvationWindow(
            closed_market_sessions=int(row["closed_market_sessions"]),
            fully_evaluated_sessions=int(row["fully_evaluated_sessions"]),
            latest_session_matches_report=bool(row["latest_session_matches_report"]),
            candidate_evaluations=int(row["candidate_evaluations"]),
            quarantined_evaluations=int(row["quarantined_evaluations"]),
            published_plans=int(row["published_plans"]),
        )
        starvation_assessment = assess_paper_strategy_starvation(starvation)
        early_window = SignalStarvationWindow(
            closed_market_sessions=int(row["early_closed_market_sessions"]),
            fully_evaluated_sessions=int(row["early_fully_evaluated_sessions"]),
            latest_session_matches_report=bool(row["early_latest_session_matches_report"]),
            candidate_evaluations=int(row["early_candidate_evaluations"]),
            quarantined_evaluations=int(row["early_quarantined_evaluations"]),
            published_plans=int(row["early_published_plans"]),
        )
        early_assessment = assess_early_signal_diagnostic(early_window)
        execution_assessment = self._execution_diagnostic_assessment(
            strategy_id=str(row["strategy_id"]),
            strategy_version=str(row["strategy_version"]),
            signal_session=row["signal_session"],
        )
        with self._factory() as session:
            budget = collect_research_budget(
                session,
                strategy_id=str(row["strategy_id"]),
                strategy_version=str(row["strategy_version"]),
                signal_session=row["signal_session"],
                as_of=datetime.now(UTC),
            )
        health = assess_learning_health(
            strategy_id=str(row["strategy_id"]),
            strategy_version=str(row["strategy_version"]),
            as_of=row["report_as_of"],
            population_complete=bool(row["latest_population_complete"]),
            sample_sufficient=elapsed_gate,
            budget={**budget, "history_symbols": history_symbols,
                    "complete_recent_sessions": early_window.fully_evaluated_sessions},
        )
        if not elapsed_gate and history_symbols < BOOTSTRAP_MINIMUM_HISTORY_SYMBOLS:
            self.wait_reasons = tuple(health["wait_reasons"])
            return None
        if elapsed_gate:
            evidence_mode = "ELAPSED_EVIDENCE"
        elif starvation_assessment.signal_status == "STARVED":
            evidence_mode = "SIGNAL_STARVATION_REPLAY"
        elif execution_assessment is not None:
            evidence_mode = "EXECUTION_DIAGNOSTIC_REPLAY"
        elif early_assessment.status == "READY" and not bool(row["early_experiment_completed"]):
            evidence_mode = "EARLY_DIAGNOSTIC_REPLAY"
            self._persist_early_diagnostic(
                source_report_id=row["source_report_id"],
                signal_session=row["signal_session"],
                report_as_of=row["report_as_of"],
                strategy_id=str(row["strategy_id"]),
                strategy_version=str(row["strategy_version"]),
                base_parameter_hash=str(row["parameter_hash"]),
                assessment=early_assessment.evidence_value(),
            )
        elif (
            health["research_eligible"] and early_window.candidate_evaluations > 0
            and early_window.fully_evaluated_sessions >= 5
        ):
            evidence_mode = "BOUNDED_RESEARCH_REPLAY"
        else:
            self.wait_reasons = tuple(health["wait_reasons"]) or (
                "WAIT_FOR_EXISTING_DIAGNOSTIC_WINDOW",
            )
            return None
        prior_parameter_trials = _prior_parameter_trial_evidence(
            row["prior_parameter_trials"],
            current_generation_cutoff=row["signal_session"],
        )
        return HypothesisInput(
            source_report_id=row["source_report_id"],
            source_report_hash=str(row["report_hash"]),
            source_set_hash=str(row["source_set_hash"]),
            base_strategy_id=str(row["strategy_id"]),
            base_strategy_version=str(row["strategy_version"]),
            base_parameter_hash=str(row["parameter_hash"]),
            base_parameters=parameters,
            evidence={
                "advisor_report": report_value,
                "learning_health": health,
                "source_signal_session": row["signal_session"].isoformat(),
                "deterministic_sample_gate": {
                    "mode": evidence_mode,
                    "elapsed_sample_sufficient": elapsed_gate,
                    "complete_252_session_symbols": history_symbols,
                    "shadow_outcomes": int(row["shadow_outcomes"]),
                    "starvation_assessment": starvation_assessment.evidence_value(),
                    "early_diagnostic_assessment": early_assessment.evidence_value(),
                    "execution_starvation_assessment": execution_assessment,
                    "historical_replay_required": not elapsed_gate,
                    "tried_parameter_hashes": [
                        item["parameter_hash"] for item in prior_parameter_trials
                    ],
                    "prior_parameter_trials": prior_parameter_trials,
                    "valid_trial_count": sum(
                        bool(item["trial_attempted"]) and item["same_generation"] is True
                        for item in prior_parameter_trials
                    ),
                    "proposal_only": True,
                    "paper_authority": False,
                    "live_authority": False,
                },
            },
        )

    def reserve_attempt(self, *, source: HypothesisInput, created_at: datetime) -> bool:
        """A failed or uncertain call spends its slot; never retry on each poll."""
        key = f"research-attempt:{source.source_report_id}"
        with self._factory.begin() as session:
            session.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key,0))"),
                {"key": f"research:{source.base_strategy_id}:{source.base_strategy_version}"},
            )
            gate = source.evidence.get("deterministic_sample_gate", {})
            signal_session = session.execute(
                text("SELECT signal_session FROM advisor_reports WHERE id=:id"),
                {"id": source.source_report_id},
            ).scalar_one()
            budget = collect_research_budget(
                session,
                strategy_id=source.base_strategy_id,
                strategy_version=source.base_strategy_version,
                signal_session=signal_session,
                as_of=created_at,
            )
            # All paid hypothesis paths obey the same rolling cost ceiling.
            if budget["recent_attempts"] >= 3 or budget["sessions_since_attempt"] < 5:
                return False
            result = session.execute(
                text("""
                INSERT INTO audit_events
                  (id,actor,action,entity_type,entity_id,event_data,occurred_at,idempotency_key)
                VALUES (:id,'system:strategy-research','STRATEGY_RESEARCH_ATTEMPT_RESERVED',
                  'advisor_report',:source,CAST(:data AS jsonb),:at,:key)
                ON CONFLICT(idempotency_key) DO NOTHING RETURNING id
            """),
                {
                    "id": uuid.uuid5(GOVERNANCE_NAMESPACE, key),
                    "source": source.source_report_id,
                    "at": created_at,
                    "key": key,
                    "data": _json(
                        {
                            "strategy_id": source.base_strategy_id,
                            "strategy_version": source.base_strategy_version,
                            "parameter_hash": source.base_parameter_hash,
                            "evidence_mode": gate.get("mode")
                            if isinstance(gate, Mapping)
                            else None,
                            "usage_status": "RESERVED_USAGE_UNKNOWN_UNTIL_RESPONSE",
                            "source_signal_session": signal_session,
                            "paper_authority": False,
                            "live_authority": False,
                        }
                    ),
                },
            )
            return result.scalar_one_or_none() is not None

    def _execution_diagnostic_assessment(
        self,
        *,
        strategy_id: str,
        strategy_version: str,
        signal_session: object,
    ) -> dict[str, object] | None:
        with self._factory() as session:
            row = (
                session.execute(
                    text(
                        """
                        SELECT assessment.id, assessment.window_ended_on,
                               assessment.window_sessions, assessment.status,
                               assessment.reason_codes, assessment.metrics,
                               assessment.source_plan_hashes,
                               assessment.source_bucket_hashes,
                               assessment.source_activity_hashes,
                               assessment.evidence_hash, assessment.complete,
                               assessment.promotable, assessment.paper_authority,
                               assessment.live_authority, assessment.created_at
                        FROM paper_execution_starvation_assessments assessment
                        WHERE assessment.strategy_id = :strategy_id
                          AND assessment.strategy_version = :strategy_version
                          AND assessment.window_ended_on = :signal_session
                          AND assessment.status IN (
                              'DAY5_DIAGNOSTIC', 'DAY10_STARVATION'
                          )
                          AND assessment.complete = true
                          AND assessment.promotable = false
                          AND assessment.paper_authority = false
                          AND assessment.live_authority = false
                        ORDER BY assessment.window_sessions DESC,
                                 assessment.created_at DESC, assessment.id DESC
                        LIMIT 1
                        """
                    ),
                    {
                        "strategy_id": strategy_id,
                        "strategy_version": strategy_version,
                        "signal_session": signal_session,
                    },
                )
                .mappings()
                .one_or_none()
            )
        return None if row is None else dict(row)

    def _persist_early_diagnostic(
        self,
        *,
        source_report_id: uuid.UUID,
        signal_session: object,
        report_as_of: datetime,
        strategy_id: str,
        strategy_version: str,
        base_parameter_hash: str,
        assessment: Mapping[str, object],
    ) -> None:
        identity = f"{strategy_id}:{strategy_version}:{base_parameter_hash}"
        idempotency_key = f"early-diagnostic-replay:{_hash_json(identity)}"
        with self._factory.begin() as session:
            session.execute(
                text(
                    """
                    INSERT INTO audit_events
                      (id, actor, action, entity_type, entity_id, event_data,
                       occurred_at, idempotency_key)
                    VALUES
                      (:id, 'system:deterministic-governor',
                       'EARLY_DIAGNOSTIC_REPLAY', 'advisor_report',
                       :entity_id, CAST(:event_data AS jsonb), :occurred_at,
                       :idempotency_key)
                    ON CONFLICT (idempotency_key) DO NOTHING
                    """
                ),
                {
                    "id": uuid.uuid5(GOVERNANCE_NAMESPACE, idempotency_key),
                    "entity_id": source_report_id,
                    "event_data": _json(
                        {
                            "signal_session": str(signal_session),
                            "strategy_id": strategy_id,
                            "strategy_version": strategy_version,
                            "base_parameter_hash": base_parameter_hash,
                            "evidence_mode": "EARLY_DIAGNOSTIC_REPLAY",
                            "assessment": dict(assessment),
                            "promotable": False,
                            "paper_authority": False,
                            "live_authority": False,
                        }
                    ),
                    "occurred_at": report_as_of.astimezone(UTC),
                    "idempotency_key": idempotency_key,
                },
            )

    def persist(
        self,
        *,
        source: HypothesisInput,
        hypothesis: StrategyHypothesis,
        reasoning_effort: str,
        prompt_version: str,
        created_at: datetime,
    ) -> bool:
        if created_at.tzinfo is None or created_at.utcoffset() is None:
            raise ValueError("created_at must be timezone-aware.")
        if (
            hypothesis.family != HYPOTHESIS_FAMILY
            or hypothesis.base_strategy_id != source.base_strategy_id
            or hypothesis.base_strategy_version != source.base_strategy_version
            or hypothesis.base_parameter_hash != source.base_parameter_hash
        ):
            raise ValueError("Hypothesis identity does not match its immutable source.")
        hypothesis_value = hypothesis.evidence_value()
        deterministic_gate = source.evidence.get("deterministic_sample_gate")
        if not isinstance(deterministic_gate, Mapping) or deterministic_gate.get("mode") not in {
            "ELAPSED_EVIDENCE",
            "EARLY_DIAGNOSTIC_REPLAY",
            "EXECUTION_DIAGNOSTIC_REPLAY",
            "SIGNAL_STARVATION_REPLAY",
            "BOUNDED_RESEARCH_REPLAY",
        }:
            raise ValueError("Hypothesis deterministic evidence mode is invalid.")
        execution_assessment = deterministic_gate.get("execution_starvation_assessment")
        execution_evidence_hash: str | None = None
        if deterministic_gate["mode"] == "EXECUTION_DIAGNOSTIC_REPLAY":
            if not isinstance(execution_assessment, Mapping):
                raise ValueError("Execution diagnostic evidence is unavailable.")
            candidate_hash = execution_assessment.get("evidence_hash")
            if (
                not isinstance(candidate_hash, str)
                or len(candidate_hash) != 64
                or any(character not in "0123456789abcdef" for character in candidate_hash)
            ):
                raise ValueError("Execution diagnostic evidence hash is invalid.")
            execution_evidence_hash = candidate_hash
        hypothesis_hash = hypothesis.hypothesis_hash
        hypothesis_id = uuid.uuid5(GOVERNANCE_NAMESPACE, f"hypothesis:{hypothesis_hash}")
        occurred_at = created_at.astimezone(UTC)
        with self._factory.begin() as session:
            session.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:identity, 0))"),
                {
                    "identity": (
                        f"strategy-hypothesis-parameters:{hypothesis.base_strategy_id}:"
                        f"{hypothesis.base_strategy_version}:"
                        f"{hypothesis.base_parameter_hash}"
                    )
                },
            )
            duplicate_parameters = session.execute(
                text(
                    """
                    SELECT EXISTS (
                      SELECT 1
                      FROM strategy_hypotheses prior
                      WHERE prior.base_strategy_id = :base_strategy_id
                        AND prior.base_strategy_version = :base_strategy_version
                        AND prior.base_parameter_hash = :base_parameter_hash
                        AND prior.hypothesis->'parameters' =
                            CAST(:parameters AS jsonb)
                    )
                    """
                ),
                {
                    "base_strategy_id": hypothesis.base_strategy_id,
                    "base_strategy_version": hypothesis.base_strategy_version,
                    "base_parameter_hash": hypothesis.base_parameter_hash,
                    "parameters": _json(hypothesis.parameters.as_json_value()),
                },
            ).scalar_one()
            if duplicate_parameters:
                _append_duplicate_suppression(
                    session,
                    source=source,
                    hypothesis=hypothesis,
                    prompt_version=prompt_version,
                    created_at=occurred_at,
                )
                return False
            inserted = session.execute(
                text(
                    """
                    INSERT INTO strategy_hypotheses
                      (id, source_report_id, schema_version, family,
                       base_strategy_id, base_strategy_version, base_parameter_hash,
                       model, reasoning_effort, prompt_version, source_set_hash,
                       hypothesis_hash, response_id, hypothesis, input_tokens,
                       output_tokens, complete, executable, created_at)
                    VALUES
                      (:id, :source_report_id, '1.0', :family,
                       :base_strategy_id, :base_strategy_version, :base_parameter_hash,
                       :model, :reasoning_effort, :prompt_version, :source_set_hash,
                       :hypothesis_hash, :response_id, CAST(:hypothesis AS jsonb),
                       :input_tokens, :output_tokens, true, false, :created_at)
                    ON CONFLICT ON CONSTRAINT uq_strategy_hypotheses_source_prompt
                    DO NOTHING
                    RETURNING id
                    """
                ),
                {
                    "id": hypothesis_id,
                    "source_report_id": source.source_report_id,
                    "family": hypothesis.family,
                    "base_strategy_id": hypothesis.base_strategy_id,
                    "base_strategy_version": hypothesis.base_strategy_version,
                    "base_parameter_hash": hypothesis.base_parameter_hash,
                    "model": hypothesis.model,
                    "reasoning_effort": reasoning_effort,
                    "prompt_version": prompt_version,
                    "source_set_hash": source.source_set_hash,
                    "hypothesis_hash": hypothesis_hash,
                    "response_id": hypothesis.response_id,
                    "hypothesis": _json(hypothesis_value),
                    "input_tokens": hypothesis.input_tokens,
                    "output_tokens": hypothesis.output_tokens,
                    "created_at": occurred_at,
                },
            ).scalar_one_or_none()
            if inserted is None:
                return False
            idempotency_key = f"strategy-hypothesis:{hypothesis_hash}"
            session.execute(
                text(
                    """
                    INSERT INTO audit_events
                      (id, actor, action, entity_type, entity_id, event_data,
                       occurred_at, idempotency_key)
                    VALUES
                      (:id, 'system:openai-hypothesis', 'STRATEGY_HYPOTHESIS_STORED',
                       'strategy_hypothesis', :entity_id, CAST(:event_data AS jsonb),
                       :occurred_at, :idempotency_key)
                    ON CONFLICT (idempotency_key) DO NOTHING
                    """
                ),
                {
                    "id": uuid.uuid5(GOVERNANCE_NAMESPACE, f"audit:{idempotency_key}"),
                    "entity_id": hypothesis_id,
                    "event_data": _json(
                        {
                            "family": hypothesis.family,
                            "base_strategy_id": hypothesis.base_strategy_id,
                            "base_strategy_version": hypothesis.base_strategy_version,
                            "changed_fields": [change.field for change in hypothesis.changes],
                            "evidence_mode": deterministic_gate["mode"],
                            "deterministic_gate_hash": _hash_json(deterministic_gate),
                            "execution_starvation_evidence_hash": execution_evidence_hash,
                            "executable": False,
                        }
                    ),
                    "occurred_at": occurred_at,
                    "idempotency_key": idempotency_key,
                },
            )
        return True

    def record_duplicate_parameter_attempt(
        self,
        *,
        source: HypothesisInput,
        hypothesis: StrategyHypothesis,
        prompt_version: str,
        created_at: datetime,
    ) -> None:
        if created_at.tzinfo is None or created_at.utcoffset() is None:
            raise ValueError("created_at must be timezone-aware.")
        with self._factory.begin() as session:
            _append_duplicate_suppression(
                session,
                source=source,
                hypothesis=hypothesis,
                prompt_version=prompt_version,
                created_at=created_at.astimezone(UTC),
            )


def run_hypothesis_cycle(
    *,
    settings: Settings,
    repository: HypothesisRepository,
    client: HypothesisClient,
    now: datetime,
) -> HypothesisCycleResult:
    if not settings.strategy_hypothesis_enabled:
        return HypothesisCycleResult("IDLE", ("STRATEGY_HYPOTHESIS_DISABLED",))
    try:
        source = repository.next_input(prompt_version=HYPOTHESIS_PROMPT_VERSION)
        if source is None:
            reasons = getattr(repository, "wait_reasons", ())
            return HypothesisCycleResult("IDLE", reasons or ("NO_QUALIFIED_HYPOTHESIS_INPUT",))
        claim = getattr(repository, "reserve_attempt", None)
        if claim is not None and not claim(source=source, created_at=now):
            return HypothesisCycleResult(
                "IDLE", ("RESEARCH_ATTEMPT_ALREADY_RESERVED_OR_BUDGET_WAIT",)
            )
        hypothesis = client.propose(source)
        if hypothesis.parameters.parameter_hash in tried_parameter_hashes(source):
            repository.record_duplicate_parameter_attempt(
                source=source,
                hypothesis=hypothesis,
                prompt_version=HYPOTHESIS_PROMPT_VERSION,
                created_at=now,
            )
            return HypothesisCycleResult("IDLE", ("HYPOTHESIS_PARAMETERS_ALREADY_TRIED",))
        created = repository.persist(
            source=source,
            hypothesis=hypothesis,
            reasoning_effort=settings.effective_strategy_reasoning_effort,
            prompt_version=HYPOTHESIS_PROMPT_VERSION,
            created_at=now,
        )
        return HypothesisCycleResult(
            "COMPLETE" if created else "IDLE",
            () if created else ("HYPOTHESIS_ALREADY_PERSISTED",),
            hypothesis_created=created,
            hypothesis_hash=hypothesis.hypothesis_hash if created else None,
            input_tokens=hypothesis.input_tokens if created else 0,
            output_tokens=hypothesis.output_tokens if created else 0,
        )
    except InputBudgetError as error:
        return HypothesisCycleResult("FAILED_CLOSED", (error.reason_code,))
    except Exception as error:
        return HypothesisCycleResult(
            "FAILED_CLOSED",
            (f"STRATEGY_HYPOTHESIS_{type(error).__name__.upper()}",),
        )


def run_governance_advisor_loop(
    *,
    settings: Settings,
    report_cycle: Callable[[datetime], Any],
    hypothesis_repository: HypothesisRepository,
    hypothesis_client: HypothesisClient,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    sleep: Callable[[float], None] = time.sleep,
    emit: Callable[[str], None] = print,
    max_cycles: int | None = None,
) -> None:
    completed = 0
    while max_cycles is None or completed < max_cycles:
        now = clock()
        emit(
            json.dumps(
                {
                    "report": {
                        "status": "RUNNING",
                        "report_created": False,
                        "reason_codes": ["ADVISOR_ANALYSIS_IN_PROGRESS"],
                    },
                    "hypothesis": {
                        "status": "IDLE",
                        "hypothesis_created": False,
                    },
                },
                sort_keys=True,
            )
        )
        report_result = report_cycle(now)
        report_value = (
            asdict(report_result)
            if hasattr(report_result, "__dataclass_fields__")
            else str(report_result)
        )
        hypothesis_result = run_hypothesis_cycle(
            settings=settings,
            repository=hypothesis_repository,
            client=hypothesis_client,
            now=now,
        )
        emit(
            json.dumps(
                {
                    "report": report_value,
                    "hypothesis": asdict(hypothesis_result),
                },
                sort_keys=True,
            )
        )
        completed += 1
        if max_cycles is None or completed < max_cycles:
            sleep(float(settings.advisor_poll_seconds))


def build_hypothesis_runtime(
    settings: Settings,
) -> tuple[PostgresHypothesisRepository, OpenAIHypothesisClient]:
    if not settings.openai_api_key:
        raise RuntimeError("OpenAI hypothesis generation is not configured.")
    factory = build_session_factory(settings)
    return (
        PostgresHypothesisRepository(factory),
        OpenAIHypothesisClient(
            settings.openai_api_key,
            model=settings.openai_strategy_model,
            reasoning_effort=settings.effective_strategy_reasoning_effort,
            max_output_tokens=settings.openai_max_output_tokens,
            base_url=settings.openai_base_url,
            input_budget=DurableInputBudget(factory),
            model_usage=DurableModelUsage(factory),
            max_input_tokens=settings.openai_strategy_max_input_tokens,
        ),
    )


def _json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _prior_parameter_trial_evidence(
    value: object, *, current_generation_cutoff: object
) -> list[dict[str, object]]:
    if not isinstance(value, list):
        raise RuntimeError("Prior strategy trial evidence is invalid.")
    evidence: list[dict[str, object]] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, dict) or not isinstance(item.get("parameters"), dict):
            raise RuntimeError("Prior strategy trial evidence is invalid.")
        parameters = DEFAULT_PARAMETERS.from_mapping(item["parameters"])
        parameter_hash = parameters.parameter_hash
        if parameter_hash in seen:
            continue
        trial_attempted = item.get("trial_attempted")
        if not isinstance(trial_attempted, bool):
            raise RuntimeError("Prior strategy trial attempt evidence is invalid.")
        cutoff = item.get("data_cutoff")
        same_generation = cutoff is not None and str(cutoff) == str(current_generation_cutoff)
        seen.add(parameter_hash)
        trial_evidence: dict[str, object] = {
            "parameter_hash": parameter_hash,
            "parameters": parameters.as_json_value(),
            "trial_attempted": trial_attempted,
            "same_generation": same_generation,
        }
        if trial_attempted and not same_generation:
            status = item.get("trial_status")
            reasons = item.get("trial_reason_codes")
            if (
                not isinstance(status, str)
                or not isinstance(reasons, list)
                or any(not isinstance(reason, str) for reason in reasons)
            ):
                raise RuntimeError("Prior strategy trial verdict is invalid.")
            trial_evidence.update(
                {
                    "prior_generation_status": status,
                    "prior_generation_reason_codes": reasons,
                }
            )
        # Same-generation holdout status, reasons, metrics, and cutoff never
        # cross the OpenAI parameter-selection boundary.
        evidence.append(trial_evidence)
    return evidence


def _append_duplicate_suppression(
    session: Session,
    *,
    source: HypothesisInput,
    hypothesis: StrategyHypothesis,
    prompt_version: str,
    created_at: datetime,
) -> None:
    deterministic_gate = source.evidence.get("deterministic_sample_gate")
    evidence_mode = (
        deterministic_gate.get("mode") if isinstance(deterministic_gate, Mapping) else None
    )
    idempotency_key = f"strategy-hypothesis-duplicate:{source.source_report_id}:{prompt_version}"
    session.execute(
        text(
            """
            INSERT INTO audit_events
              (id, actor, action, entity_type, entity_id, event_data,
               occurred_at, idempotency_key)
            VALUES
              (:id, 'system:strategy-hypothesis',
               'STRATEGY_HYPOTHESIS_DUPLICATE_SUPPRESSED',
               'advisor_report', :entity_id, CAST(:event_data AS jsonb),
               :occurred_at, :idempotency_key)
            ON CONFLICT (idempotency_key) DO NOTHING
            """
        ),
        {
            "id": uuid.uuid5(GOVERNANCE_NAMESPACE, f"audit:{idempotency_key}"),
            "entity_id": source.source_report_id,
            "event_data": _json(
                {
                    "prompt_version": prompt_version,
                    "base_strategy_id": source.base_strategy_id,
                    "base_strategy_version": source.base_strategy_version,
                    "base_parameter_hash": source.base_parameter_hash,
                    "evidence_mode": evidence_mode,
                    "proposed_parameter_hash": hypothesis.parameters.parameter_hash,
                    "response_id": hypothesis.response_id,
                    "model": hypothesis.model,
                    "input_tokens": hypothesis.input_tokens,
                    "output_tokens": hypothesis.output_tokens,
                    "reason_codes": ["HYPOTHESIS_PARAMETERS_ALREADY_TRIED"],
                    "paper_authority": False,
                    "live_authority": False,
                }
            ),
            "occurred_at": created_at,
            "idempotency_key": idempotency_key,
        },
    )


def _hash_json(value: object) -> str:
    return hashlib.sha256(_json(value).encode()).hexdigest()
