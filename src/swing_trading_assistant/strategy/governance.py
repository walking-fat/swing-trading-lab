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
)

GOVERNANCE_NAMESPACE = uuid.UUID("846458e3-3800-4746-96f4-695458441d70")
BOOTSTRAP_MINIMUM_HISTORY_SYMBOLS = 50
BOOTSTRAP_MINIMUM_EVALUATED_SYMBOLS = 50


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


class PostgresHypothesisRepository:
    def __init__(self, factory: sessionmaker[Session]) -> None:
        self._factory = factory

    def next_input(self, *, prompt_version: str) -> HypothesisInput | None:
        with self._factory() as session:
            row = (
                session.execute(
                    text(
                        """
                    WITH history_coverage AS (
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
                           (
                             SELECT count(DISTINCT evaluation.instrument_id)
                             FROM strategy_evaluations evaluation
                             WHERE evaluation.strategy_version_id = strategy.id
                           ) AS evaluated_symbols,
                           (SELECT count(*) FROM shadow_candidate_outcomes)
                             AS shadow_outcomes
                    FROM advisor_reports report
                    JOIN strategy_versions strategy
                      ON strategy.strategy_id = report.strategy_id
                     AND strategy.version = report.strategy_version
                    LEFT JOIN strategy_parameter_sets parameters
                      ON parameters.strategy_version_id = strategy.id
                    CROSS JOIN history_coverage
                    WHERE (
                        COALESCE(
                          (report.report->>'sample_sufficient_for_strategy_change')
                            ::boolean,
                          false
                        )
                        OR (
                          history_coverage.symbols >= :minimum_history_symbols
                          AND (
                            SELECT count(DISTINCT evaluation.instrument_id)
                            FROM strategy_evaluations evaluation
                            WHERE evaluation.strategy_version_id = strategy.id
                          ) >= :minimum_evaluated_symbols
                        )
                      )
                      AND NOT EXISTS (
                        SELECT 1 FROM strategy_hypotheses hypothesis
                        WHERE hypothesis.source_report_id = report.id
                          AND hypothesis.prompt_version = :prompt_version
                      )
                    ORDER BY report.signal_session DESC, report.created_at DESC
                    LIMIT 1
                    """
                    ),
                    {
                        "prompt_version": prompt_version,
                        "minimum_history_symbols": BOOTSTRAP_MINIMUM_HISTORY_SYMBOLS,
                        "minimum_evaluated_symbols": BOOTSTRAP_MINIMUM_EVALUATED_SYMBOLS,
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
        evaluated_symbols = int(row["evaluated_symbols"])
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
                    "mode": "ELAPSED_EVIDENCE" if elapsed_gate else "BOOTSTRAP_REPLAY",
                    "elapsed_sample_sufficient": elapsed_gate,
                    "complete_252_session_symbols": history_symbols,
                    "evaluated_symbols": evaluated_symbols,
                    "shadow_outcomes": int(row["shadow_outcomes"]),
                    "proposal_only": True,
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


def _hash_json(value: object) -> str:
    return hashlib.sha256(_json(value).encode()).hexdigest()
