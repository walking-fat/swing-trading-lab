"""Durable hypothesis boundary for autonomous, Paper-only strategy governance."""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from swing_trading_assistant.config import Settings
from swing_trading_assistant.database import build_session_factory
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
    MINIMUM_SIGNAL_STARVATION_SESSIONS,
    SignalStarvationWindow,
    assess_paper_strategy_starvation,
)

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

    def next_input(self, *, prompt_version: str) -> HypothesisInput | None:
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
                        GROUP BY instrument.id
                        HAVING count(DISTINCT bar.session_date) >= 252
                      ) complete_symbol
                    )
                    SELECT report.id AS source_report_id, report.report_hash,
                           report.source_set_hash, report.strategy_id,
                           report.strategy_version, report.report,
                           strategy.parameter_hash, parameters.parameters,
                           COALESCE(
                             (report.report->>'sample_sufficient_for_strategy_change')
                               ::boolean,
                             false
                           ) AS elapsed_sample_gate,
                           history_coverage.symbols AS history_symbols,
                           starvation.closed_market_sessions,
                           starvation.fully_evaluated_sessions,
                           starvation.latest_session_matches_report,
                           starvation.candidate_evaluations,
                           starvation.quarantined_evaluations,
                           (SELECT count(*) FROM shadow_candidate_outcomes)
                             AS shadow_outcomes,
                           COALESCE(
                             (
                               SELECT jsonb_agg(
                                 jsonb_build_object(
                                   'parameters', prior.hypothesis->'parameters',
                                   'trial_status', trial.status,
                                   'trial_reason_codes', trial.reason_codes,
                                   'data_cutoff', trial.data_cutoff
                                 )
                                 ORDER BY (trial.status IS NOT NULL) DESC,
                                          prior.created_at DESC, prior.id DESC
                               )
                               FROM strategy_hypotheses prior
                               LEFT JOIN LATERAL (
                                 SELECT candidate.status,
                                        candidate.reason_codes,
                                        candidate.data_cutoff
                                 FROM strategy_trials candidate
                                 WHERE candidate.hypothesis_id = prior.id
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
                        SELECT session.session_date
                        FROM market_sessions session
                        WHERE session.session_date <= report.signal_session
                          AND session.close_at <= report.as_of
                        ORDER BY session.session_date DESC
                        LIMIT :minimum_signal_starvation_sessions
                      ),
                      per_session AS (
                        SELECT recent.session_date,
                               release.id IS NOT NULL
                                 AND release.complete = true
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
                               coverage.quarantined_evaluations
                        FROM recent_sessions recent
                        LEFT JOIN paper_universe_releases release
                          ON release.signal_session = recent.session_date
                         AND release.policy_version =
                             'paper-research-dynamic-100-v1'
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
                                   AS quarantined_evaluations
                        ) coverage ON true
                      )
                      SELECT count(*) AS closed_market_sessions,
                             count(*) FILTER (WHERE population_complete)
                               AS fully_evaluated_sessions,
                             COALESCE(
                               max(session_date) = report.signal_session,
                               false
                             ) AS latest_session_matches_report,
                             COALESCE(sum(candidate_evaluations), 0)
                               AS candidate_evaluations,
                             COALESCE(sum(quarantined_evaluations), 0)
                               AS quarantined_evaluations
                      FROM per_session
                    ) starvation
                    WHERE NOT EXISTS (
                        SELECT 1 FROM strategy_hypotheses hypothesis
                        WHERE hypothesis.source_report_id = report.id
                          AND hypothesis.prompt_version = :prompt_version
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
                        "minimum_signal_starvation_sessions": (
                            MINIMUM_SIGNAL_STARVATION_SESSIONS
                        ),
                    },
                )
                .mappings()
                .one_or_none()
            )
        if row is None:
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
        )
        starvation_assessment = assess_paper_strategy_starvation(starvation)
        if not elapsed_gate and (
            history_symbols < BOOTSTRAP_MINIMUM_HISTORY_SYMBOLS
            or starvation_assessment.signal_status != "STARVED"
        ):
            return None
        prior_parameter_trials = _prior_parameter_trial_evidence(
            row["prior_parameter_trials"]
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
                "deterministic_sample_gate": {
                    "mode": (
                        "ELAPSED_EVIDENCE"
                        if elapsed_gate
                        else "SIGNAL_STARVATION_REPLAY"
                    ),
                    "elapsed_sample_sufficient": elapsed_gate,
                    "complete_252_session_symbols": history_symbols,
                    "shadow_outcomes": int(row["shadow_outcomes"]),
                    "starvation_assessment": starvation_assessment.evidence_value(),
                    "historical_replay_required": not elapsed_gate,
                    "tried_parameter_hashes": [
                        item["parameter_hash"] for item in prior_parameter_trials
                    ],
                    "prior_parameter_trials": prior_parameter_trials,
                    "proposal_only": True,
                    "paper_authority": False,
                    "live_authority": False,
                },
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
        hypothesis_hash = hypothesis.hypothesis_hash
        hypothesis_id = uuid.uuid5(GOVERNANCE_NAMESPACE, f"hypothesis:{hypothesis_hash}")
        occurred_at = created_at.astimezone(UTC)
        with self._factory.begin() as session:
            session.execute(
                text(
                    "SELECT pg_advisory_xact_lock(hashtextextended(:identity, 0))"
                ),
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
            return HypothesisCycleResult("IDLE", ("NO_QUALIFIED_HYPOTHESIS_INPUT",))
        hypothesis = client.propose(source)
        if hypothesis.parameters.parameter_hash in tried_parameter_hashes(source):
            repository.record_duplicate_parameter_attempt(
                source=source,
                hypothesis=hypothesis,
                prompt_version=HYPOTHESIS_PROMPT_VERSION,
                created_at=now,
            )
            return HypothesisCycleResult(
                "IDLE", ("HYPOTHESIS_PARAMETERS_ALREADY_TRIED",)
            )
        created = repository.persist(
            source=source,
            hypothesis=hypothesis,
            reasoning_effort=settings.openai_reasoning_effort,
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
    return (
        PostgresHypothesisRepository(build_session_factory(settings)),
        OpenAIHypothesisClient(
            settings.openai_api_key,
            model=settings.openai_strategy_model,
            reasoning_effort=settings.openai_reasoning_effort,
            max_output_tokens=settings.openai_max_output_tokens,
            base_url=settings.openai_base_url,
        ),
    )


def _json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _prior_parameter_trial_evidence(value: object) -> list[dict[str, object]]:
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
        trial_status = item.get("trial_status")
        trial_reasons = item.get("trial_reason_codes")
        if trial_status is not None and not isinstance(trial_status, str):
            raise RuntimeError("Prior strategy trial status is invalid.")
        if trial_reasons is not None and (
            not isinstance(trial_reasons, list)
            or any(not isinstance(reason, str) for reason in trial_reasons)
        ):
            raise RuntimeError("Prior strategy trial reasons are invalid.")
        seen.add(parameter_hash)
        evidence.append(
            {
                "parameter_hash": parameter_hash,
                "parameters": parameters.as_json_value(),
                "trial_status": trial_status,
                "trial_reason_codes": trial_reasons or [],
                "data_cutoff": (
                    None if item.get("data_cutoff") is None else str(item["data_cutoff"])
                ),
            }
        )
    return evidence


def _append_duplicate_suppression(
    session: Session,
    *,
    source: HypothesisInput,
    hypothesis: StrategyHypothesis,
    prompt_version: str,
    created_at: datetime,
) -> None:
    idempotency_key = (
        f"strategy-hypothesis-duplicate:{source.source_report_id}:{prompt_version}"
    )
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
