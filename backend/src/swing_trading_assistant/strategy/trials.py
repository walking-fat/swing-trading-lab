"""Deterministic, append-only Challenger trial orchestration."""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, Literal, Protocol, cast

from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from swing_trading_assistant.config import Settings
from swing_trading_assistant.database import build_session_factory
from swing_trading_assistant.paper_universe import universe_policy_for_version
from swing_trading_assistant.paper_universe_coverage import (
    SUPPORTED_UNIVERSE_POLICIES,
    research_population_complete,
    research_population_sql,
    research_release_complete,
)
from swing_trading_assistant.persistence.research_dispositions import (
    GOVERNOR_REVIEWER,
    ResearchDisposition,
    append_disposition,
    trial_disposition,
)
from swing_trading_assistant.strategy.backtest import (
    EVALUATOR_VERSION as REPLAY_EVALUATOR_VERSION,
)
from swing_trading_assistant.strategy.backtest import (
    PORTFOLIO_REPLAY_CAPABILITY_REASONS,
    STRATEGY_LOOKBACK_SESSIONS,
    ChallengerTrial,
    evaluate_challenger,
)
from swing_trading_assistant.strategy.champion_v1 import (
    DEFAULT_PARAMETERS,
    DailyBar,
    TrendPullbackParameters,
)
from swing_trading_assistant.strategy.champion_v1.identity import (
    STRATEGY_ID,
    SUPPORTED_BASELINE_IDENTITIES,
)

_LOGGER = logging.getLogger(__name__)
TRIAL_NAMESPACE = uuid.UUID("8d3f8080-604f-4bc6-b762-83cc9a330748")
EVALUATOR_VERSION = "trend-pullback-governance-v5"
TRIAL_GOVERNANCE_SCHEMA_VERSION = "paper-challenger-governance-v4"
MAXIMUM_EVALUATION_FAILURES_PER_SOURCE = 3
MAXIMUM_REPLAY_SESSIONS = 756
MAXIMUM_VALID_TRIALS_PER_GENERATION = 8
MAXIMUM_TRIALS_PER_GOVERNOR_CYCLE = MAXIMUM_VALID_TRIALS_PER_GENERATION
REVIEWED_CORE_UNIVERSE_SIZE = 54
CHAMPION_EVALUATION_LINEAGE_SESSIONS = 252
FROZEN_REPLAY_EVIDENCE_CHANGED = "FROZEN_REPLAY_EVIDENCE_CHANGED"


@dataclass(frozen=True, slots=True)
class PaperShadowComparison:
    paper_closed_trades: int
    shadow_observations: int
    paper_average_gross_return: Decimal | None
    shadow_average_close_return: Decimal | None
    evidence_hash: str

    def __post_init__(self) -> None:
        if (
            type(self.paper_closed_trades) is not int
            or self.paper_closed_trades < 0
            or type(self.shadow_observations) is not int
            or self.shadow_observations < 0
        ):
            raise ValueError("Paper/shadow comparison counts must be non-negative.")
        for value in (
            self.paper_average_gross_return,
            self.shadow_average_close_return,
        ):
            if value is not None and not value.is_finite():
                raise ValueError("Paper/shadow comparison returns must be finite.")
        _digest(self.evidence_hash, "paper/shadow evidence hash")

    @property
    def complete(self) -> bool:
        return (
            self.paper_closed_trades > 0
            and self.shadow_observations > 0
            and self.paper_average_gross_return is not None
            and self.shadow_average_close_return is not None
        )

    @property
    def return_delta(self) -> Decimal | None:
        if self.paper_average_gross_return is None or self.shadow_average_close_return is None:
            return None
        return self.paper_average_gross_return - self.shadow_average_close_return


@dataclass(frozen=True, slots=True)
class TrialInput:
    hypothesis_id: uuid.UUID
    hypothesis_hash: str
    base_strategy_id: str
    base_strategy_version: str
    base_parameter_hash: str
    base_parameters: TrendPullbackParameters
    challenger_parameters: TrendPullbackParameters
    bars_by_symbol: Mapping[str, tuple[DailyBar, ...]]
    symbol_buckets: Mapping[str, str]
    source_set_hash: str
    evidence_mode: Literal[
        "ELAPSED_EVIDENCE",
        "EARLY_DIAGNOSTIC_REPLAY",
        "EXECUTION_DIAGNOSTIC_REPLAY",
        "SIGNAL_STARVATION_REPLAY",
        "BOUNDED_RESEARCH_REPLAY",
    ] = "SIGNAL_STARVATION_REPLAY"
    valid_trial_ordinal: int = 1
    current_champion_calibration: Mapping[str, object] | None = None
    paper_shadow_comparison: PaperShadowComparison | None = None

    def __post_init__(self) -> None:
        if not is_valid_trial_ordinal(self.valid_trial_ordinal):
            raise ValueError(
                f"Valid trial ordinal must be between 1 and {MAXIMUM_VALID_TRIALS_PER_GENERATION}."
            )
        if self.evidence_mode not in {
            "ELAPSED_EVIDENCE",
            "EARLY_DIAGNOSTIC_REPLAY",
            "EXECUTION_DIAGNOSTIC_REPLAY",
            "SIGNAL_STARVATION_REPLAY",
            "BOUNDED_RESEARCH_REPLAY",
        }:
            raise ValueError("Trial evidence mode is invalid.")
        _digest(self.source_set_hash, "source set hash")
        _digest(self.hypothesis_hash, "hypothesis hash")
        if not self.bars_by_symbol:
            raise ValueError("Trial replay bars must not be empty.")
        candidate_symbols = set(self.bars_by_symbol) - {"SPY"}
        if (
            not {"QQQ", "XLK"}.issubset(candidate_symbols)
            or set(self.symbol_buckets) != candidate_symbols
            or any(
                symbol != symbol.strip().upper() or not bucket or bucket != bucket.strip().lower()
                for symbol, bucket in self.symbol_buckets.items()
            )
        ):
            raise ValueError(
                "Trial replay buckets must exactly cover normalized candidate symbols."
            )

    @property
    def family_generation_id(self) -> str:
        return _hash_json(
            {
                "family": "trend_pullback_v1",
                "base_strategy_id": self.base_strategy_id,
                "base_strategy_version": self.base_strategy_version,
                "base_parameter_hash": self.base_parameter_hash,
                "data_cutoff": self.data_cutoff,
            }
        )

    @property
    def data_cutoff(self) -> date:
        if any(not bars for bars in self.bars_by_symbol.values()):
            raise ValueError("Trial replay bars must be non-empty.")
        cutoffs = {bars[-1].session for bars in self.bars_by_symbol.values()}
        if len(cutoffs) != 1:
            raise ValueError("Trial replay bars must share one non-empty data cutoff.")
        return next(iter(cutoffs))

    @property
    def frozen_holdout_id(self) -> str:
        return _hash_json(
            {
                "family_generation_id": self.family_generation_id,
                "source_set_hash": self.source_set_hash,
                "data_cutoff": self.data_cutoff,
            }
        )


@dataclass(frozen=True, slots=True)
class TrialCycleResult:
    status: str
    reason_codes: tuple[str, ...]
    trial_created: bool = False
    trial_hash: str | None = None
    promotable: bool = False
    trials_created: int = 0
    batch_limit_reached: bool = False


@dataclass(frozen=True, slots=True)
class _LoadedReplaySource:
    bars_by_symbol: Mapping[str, tuple[DailyBar, ...]]
    symbol_buckets: Mapping[str, str]
    source_set_hash: str
    strategy_id: str
    strategy_version: str


class TrialRepository(Protocol):
    def next_input(self, *, evaluator_version: str) -> TrialInput | None: ...

    def persist(
        self,
        *,
        source: TrialInput,
        trial: ChallengerTrial,
        created_at: datetime,
    ) -> bool: ...


class PostgresTrialRepository:
    """Load identical immutable evidence for both variants and store one verdict."""

    def __init__(self, factory: sessionmaker[Session]) -> None:
        self._factory = factory
        self.wait_reasons: tuple[str, ...] = ()

    def next_input(self, *, evaluator_version: str) -> TrialInput | None:
        self.wait_reasons = ()
        with self._factory() as session:
            has_candidate: bool = session.execute(
                text(
                    """
                    WITH active_paper AS (
                      SELECT strategy.strategy_id, strategy.version,
                             strategy.parameter_hash,
                             activation.paper_authority,
                             activation.live_authority
                      FROM paper_strategy_activation_events activation
                      JOIN strategy_versions strategy
                        ON strategy.id = activation.strategy_version_id
                      ORDER BY activation.occurred_at DESC, activation.id DESC
                      LIMIT 1
                    )
                    SELECT EXISTS (
                      SELECT 1
                      FROM strategy_hypotheses hypothesis
                      JOIN audit_events hypothesis_audit
                        ON hypothesis_audit.entity_type = 'strategy_hypothesis'
                       AND hypothesis_audit.entity_id = hypothesis.id
                       AND hypothesis_audit.action = 'STRATEGY_HYPOTHESIS_STORED'
                      JOIN active_paper active
                        ON active.strategy_id = hypothesis.base_strategy_id
                       AND active.version = hypothesis.base_strategy_version
                       AND active.parameter_hash = hypothesis.base_parameter_hash
                      WHERE active.paper_authority = true
                        AND active.live_authority = false
                        AND hypothesis_audit.event_data->>'evidence_mode' IN
                            ('ELAPSED_EVIDENCE', 'EARLY_DIAGNOSTIC_REPLAY',
                             'EXECUTION_DIAGNOSTIC_REPLAY',
                             'SIGNAL_STARVATION_REPLAY', 'BOUNDED_RESEARCH_REPLAY')
                        AND (
                          NOT EXISTS (
                            SELECT 1
                            FROM strategy_trials prior
                            JOIN strategy_hypotheses prior_hypothesis
                              ON prior_hypothesis.id = prior.hypothesis_id
                            WHERE prior.evaluator_version = :evaluator_version
                              AND prior_hypothesis.base_strategy_id =
                                    hypothesis.base_strategy_id
                              AND prior_hypothesis.base_strategy_version =
                                    hypothesis.base_strategy_version
                              AND prior_hypothesis.base_parameter_hash =
                                    hypothesis.base_parameter_hash
                              AND prior_hypothesis.hypothesis->'parameters' =
                                    hypothesis.hypothesis->'parameters'
                          )
                          OR (
                            COALESCE((
                              SELECT latest.status = 'INCOMPLETE'
                                     OR (
                                       latest.status = 'QUALIFIED'
                                       AND latest.promotable = true
                                     )
                              FROM strategy_trials latest
                              JOIN strategy_hypotheses latest_hypothesis
                                ON latest_hypothesis.id = latest.hypothesis_id
                              WHERE latest.evaluator_version = :evaluator_version
                                AND latest_hypothesis.base_strategy_id =
                                      hypothesis.base_strategy_id
                                AND latest_hypothesis.base_strategy_version =
                                      hypothesis.base_strategy_version
                                AND latest_hypothesis.base_parameter_hash =
                                      hypothesis.base_parameter_hash
                                AND latest_hypothesis.hypothesis->'parameters' =
                                      hypothesis.hypothesis->'parameters'
                              ORDER BY latest.data_cutoff DESC,
                                       latest.created_at DESC,
                                       latest.id DESC
                              LIMIT 1
                            ), false)
                            AND NOT EXISTS (
                              SELECT 1
                              FROM paper_strategy_activation_events activation
                              JOIN strategy_trials activated_trial
                                ON activated_trial.id = activation.trial_id
                              JOIN strategy_hypotheses activated_hypothesis
                                ON activated_hypothesis.id =
                                   activated_trial.hypothesis_id
                              WHERE activated_hypothesis.base_strategy_id =
                                      hypothesis.base_strategy_id
                                AND activated_hypothesis.base_strategy_version =
                                      hypothesis.base_strategy_version
                                AND activated_hypothesis.base_parameter_hash =
                                      hypothesis.base_parameter_hash
                                AND activated_hypothesis.hypothesis->'parameters' =
                                      hypothesis.hypothesis->'parameters'
                            )
                          )
                        )
                    )
                    """
                ),
                {"evaluator_version": evaluator_version},
            ).scalar_one()
            if not has_candidate:
                return None
            replay_source = _load_replay_bars(session)
            bars_by_symbol = replay_source.bars_by_symbol
            symbol_buckets = replay_source.symbol_buckets
            source_set_hash = replay_source.source_set_hash
            data_cutoff = next(iter(bars_by_symbol.values()))[-1].session
            frozen = _frozen_generation_context(
                session,
                evaluator_version=evaluator_version,
                data_cutoff=data_cutoff,
            )
            if frozen is not None and source_set_hash != frozen[1]:
                # The frozen generation stays authoritative; it produces no
                # further trials until the next data cutoff starts a new one.
                _LOGGER.warning(
                    "STRATEGY_TRIAL_WAITING reason=%s data_cutoff=%s; frozen "
                    "generation kept, no trial this cycle.",
                    FROZEN_REPLAY_EVIDENCE_CHANGED, data_cutoff.isoformat(),
                )
                self.wait_reasons = (FROZEN_REPLAY_EVIDENCE_CHANGED,)
                return None
            valid_trial_ordinal = _next_valid_trial_ordinal(0 if frozen is None else frozen[3])
            if valid_trial_ordinal is None:
                return None
            row = (
                session.execute(
                    text(
                        """
                    WITH active_paper AS (
                      SELECT strategy.strategy_id, strategy.version,
                             strategy.parameter_hash,
                             activation.paper_authority,
                             activation.live_authority
                      FROM paper_strategy_activation_events activation
                      JOIN strategy_versions strategy
                        ON strategy.id = activation.strategy_version_id
                      ORDER BY activation.occurred_at DESC, activation.id DESC
                      LIMIT 1
                    )
                    SELECT
                           (
                        SELECT count(*) FROM audit_events failed
                        WHERE failed.action = 'STRATEGY_TRIAL_EVALUATION_FAILED'
                          AND failed.event_data->>'evaluator_version' = :evaluator_version
                          AND failed.event_data->>'source_set_hash' = :source_set_hash
                          AND failed.event_data->>'base_parameter_hash' =
                                hypothesis.base_parameter_hash
                          AND failed.event_data->'parameters' = hypothesis.hypothesis->'parameters'
                      ) AS evaluation_failures,
                           hypothesis.id, hypothesis.hypothesis_hash,
                           hypothesis.base_strategy_id,
                           hypothesis.base_strategy_version,
                           hypothesis.base_parameter_hash,
                           hypothesis.hypothesis,
                           hypothesis_audit.event_data->>'evidence_mode'
                             AS evidence_mode,
                           source_report.report AS source_report,
                           strategy.id AS strategy_version_id,
                           parameters.parameters AS base_parameters
                    FROM strategy_hypotheses hypothesis
                    JOIN audit_events hypothesis_audit
                      ON hypothesis_audit.entity_type = 'strategy_hypothesis'
                     AND hypothesis_audit.entity_id = hypothesis.id
                     AND hypothesis_audit.action = 'STRATEGY_HYPOTHESIS_STORED'
                    JOIN advisor_reports source_report
                      ON source_report.id = hypothesis.source_report_id
                    JOIN active_paper active
                      ON active.strategy_id = hypothesis.base_strategy_id
                     AND active.version = hypothesis.base_strategy_version
                     AND active.parameter_hash = hypothesis.base_parameter_hash
                    JOIN strategy_versions strategy
                      ON strategy.strategy_id = hypothesis.base_strategy_id
                     AND strategy.version = hypothesis.base_strategy_version
                    LEFT JOIN strategy_parameter_sets parameters
                      ON parameters.strategy_version_id = strategy.id
                    WHERE active.paper_authority = true
                      AND active.live_authority = false
                      AND hypothesis_audit.event_data->>'evidence_mode' IN
                          ('ELAPSED_EVIDENCE', 'EARLY_DIAGNOSTIC_REPLAY',
                           'EXECUTION_DIAGNOSTIC_REPLAY',
                           'SIGNAL_STARVATION_REPLAY', 'BOUNDED_RESEARCH_REPLAY')
                      AND (
                        NOT EXISTS (
                          SELECT 1
                          FROM strategy_trials prior
                          JOIN strategy_hypotheses prior_hypothesis
                            ON prior_hypothesis.id = prior.hypothesis_id
                          WHERE prior.evaluator_version = :evaluator_version
                            AND prior_hypothesis.base_strategy_id =
                                  hypothesis.base_strategy_id
                            AND prior_hypothesis.base_strategy_version =
                                  hypothesis.base_strategy_version
                            AND prior_hypothesis.base_parameter_hash =
                                  hypothesis.base_parameter_hash
                            AND prior_hypothesis.hypothesis->'parameters' =
                                  hypothesis.hypothesis->'parameters'
                        )
                        OR (
                          COALESCE((
                            SELECT latest.status = 'INCOMPLETE'
                                   OR (
                                     latest.status = 'QUALIFIED'
                                     AND latest.promotable = true
                                   )
                            FROM strategy_trials latest
                            JOIN strategy_hypotheses latest_hypothesis
                              ON latest_hypothesis.id = latest.hypothesis_id
                            WHERE latest.evaluator_version = :evaluator_version
                              AND latest_hypothesis.base_strategy_id =
                                    hypothesis.base_strategy_id
                              AND latest_hypothesis.base_strategy_version =
                                    hypothesis.base_strategy_version
                              AND latest_hypothesis.base_parameter_hash =
                                    hypothesis.base_parameter_hash
                              AND latest_hypothesis.hypothesis->'parameters' =
                                    hypothesis.hypothesis->'parameters'
                            ORDER BY latest.data_cutoff DESC,
                                     latest.created_at DESC,
                                     latest.id DESC
                            LIMIT 1
                          ), false)
                          AND NOT EXISTS (
                            SELECT 1
                            FROM paper_strategy_activation_events activation
                            JOIN strategy_trials activated_trial
                              ON activated_trial.id = activation.trial_id
                            JOIN strategy_hypotheses activated_hypothesis
                              ON activated_hypothesis.id =
                                 activated_trial.hypothesis_id
                            WHERE activated_hypothesis.base_strategy_id =
                                    hypothesis.base_strategy_id
                              AND activated_hypothesis.base_strategy_version =
                                    hypothesis.base_strategy_version
                              AND activated_hypothesis.base_parameter_hash =
                                    hypothesis.base_parameter_hash
                              AND activated_hypothesis.hypothesis->'parameters' =
                                    hypothesis.hypothesis->'parameters'
                          )
                        )
                      )
                      AND NOT EXISTS (
                        SELECT 1
                        FROM strategy_trials current_trial
                        JOIN strategy_hypotheses current_hypothesis
                          ON current_hypothesis.id = current_trial.hypothesis_id
                        WHERE current_trial.evaluator_version = :evaluator_version
                          AND current_trial.data_cutoff = :data_cutoff
                          AND current_hypothesis.base_strategy_id =
                                hypothesis.base_strategy_id
                          AND current_hypothesis.base_strategy_version =
                                hypothesis.base_strategy_version
                          AND current_hypothesis.base_parameter_hash =
                                hypothesis.base_parameter_hash
                          AND current_hypothesis.hypothesis->'parameters' =
                                hypothesis.hypothesis->'parameters'
                      )
                    ORDER BY evaluation_failures,
                      CASE WHEN EXISTS (
                        SELECT 1
                        FROM strategy_trials prior
                        JOIN strategy_hypotheses prior_hypothesis
                          ON prior_hypothesis.id = prior.hypothesis_id
                        WHERE prior.evaluator_version = :evaluator_version
                          AND prior_hypothesis.base_strategy_id =
                                hypothesis.base_strategy_id
                          AND prior_hypothesis.base_strategy_version =
                                hypothesis.base_strategy_version
                          AND prior_hypothesis.base_parameter_hash =
                                hypothesis.base_parameter_hash
                          AND prior_hypothesis.hypothesis->'parameters' =
                                hypothesis.hypothesis->'parameters'
                      ) THEN 1 ELSE 0 END,
                      hypothesis.created_at, hypothesis.id
                    LIMIT 1
                    """
                    ),
                    {
                        "evaluator_version": evaluator_version,
                        "data_cutoff": data_cutoff,
                        "source_set_hash": source_set_hash,
                    },
                )
                .mappings()
                .one_or_none()
            )
            if row is None:
                return None
            if row["evaluation_failures"] >= MAXIMUM_EVALUATION_FAILURES_PER_SOURCE:
                self.wait_reasons = (
                    "TRIAL_EVALUATION_BUDGET_EXHAUSTED",
                    "WAIT_FOR_NEW_REPLAY_SOURCE_OR_EVALUATOR_VERSION",
                )
                return None
            if (
                row["base_strategy_id"] != replay_source.strategy_id
                or row["base_strategy_version"] != replay_source.strategy_version
            ):
                raise RuntimeError(
                    "Replay universe strategy identity changed while loading evidence."
                )
            return self._build_input(
                dict(row),
                bars_by_symbol=bars_by_symbol,
                symbol_buckets=symbol_buckets,
                source_set_hash=source_set_hash,
                valid_trial_ordinal=valid_trial_ordinal,
                frozen_holdout_id=None if frozen is None else frozen[2],
            )

    def _build_input(
        self,
        row: Mapping[str, Any],
        *,
        bars_by_symbol: Mapping[str, tuple[DailyBar, ...]],
        symbol_buckets: Mapping[str, str],
        source_set_hash: str,
        valid_trial_ordinal: int,
        frozen_holdout_id: str | None,
    ) -> TrialInput:
        base_parameters = _base_parameters(row)
        hypothesis = row["hypothesis"]
        if not isinstance(hypothesis, dict):
            raise RuntimeError("Stored strategy hypothesis is invalid.")
        proposed = hypothesis.get("parameters")
        if not isinstance(proposed, dict):
            raise RuntimeError("Stored Challenger parameters are invalid.")
        challenger_parameters = TrendPullbackParameters.from_mapping(proposed)
        source = TrialInput(
            hypothesis_id=_uuid(row["id"], "hypothesis id"),
            hypothesis_hash=_digest(row["hypothesis_hash"], "hypothesis hash"),
            base_strategy_id=str(row["base_strategy_id"]),
            base_strategy_version=str(row["base_strategy_version"]),
            base_parameter_hash=_digest(row["base_parameter_hash"], "base parameter hash"),
            base_parameters=base_parameters,
            challenger_parameters=challenger_parameters,
            bars_by_symbol=bars_by_symbol,
            symbol_buckets=symbol_buckets,
            source_set_hash=source_set_hash,
            evidence_mode=cast(
                Literal[
                    "ELAPSED_EVIDENCE",
                    "EARLY_DIAGNOSTIC_REPLAY",
                    "EXECUTION_DIAGNOSTIC_REPLAY",
                    "SIGNAL_STARVATION_REPLAY",
                    "BOUNDED_RESEARCH_REPLAY",
                ],
                str(row["evidence_mode"]),
            ),
            valid_trial_ordinal=valid_trial_ordinal,
            current_champion_calibration=_current_champion_calibration(row),
        )
        if frozen_holdout_id is not None and source.frozen_holdout_id != frozen_holdout_id:
            raise RuntimeError("Frozen Challenger holdout identity changed.")
        return source

    def record_evaluation_failure(
        self, *, source: TrialInput, reason_code: str, occurred_at: datetime
    ) -> None:
        """Retain bounded, sanitized recovery evidence without modifying trial history."""
        key = _hash_json(
            {
                "evaluator_version": EVALUATOR_VERSION,
                "source_set_hash": source.source_set_hash,
                "base_parameter_hash": source.base_parameter_hash,
                "parameters": source.challenger_parameters.as_json_value(),
            }
        )
        with self._factory.begin() as session:
            session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": int(key[:15], 16)})
            attempts: int = session.execute(
                text("""
                SELECT count(*) FROM audit_events
                WHERE action = 'STRATEGY_TRIAL_EVALUATION_FAILED'
                  AND event_data->>'recovery_key' = :key
            """),
                {"key": key},
            ).scalar_one()
            if attempts >= MAXIMUM_EVALUATION_FAILURES_PER_SOURCE:
                return
            identity = f"trial-evaluation-failure:{key}:{attempts + 1}"
            session.execute(
                text("""
                INSERT INTO audit_events
                  (id, actor, action, entity_type, entity_id, event_data,
                   occurred_at, idempotency_key)
                VALUES (:id, 'system:deterministic-governor',
                  'STRATEGY_TRIAL_EVALUATION_FAILED', 'strategy_hypothesis',
                  :entity_id, CAST(:event_data AS jsonb), :occurred_at, :key)
                ON CONFLICT (idempotency_key) DO NOTHING
            """),
                {
                    "id": uuid.uuid5(TRIAL_NAMESPACE, identity),
                    "entity_id": source.hypothesis_id,
                    "key": identity,
                    "occurred_at": occurred_at,
                    "event_data": _json(
                        {
                            "recovery_key": key,
                            "evaluator_version": EVALUATOR_VERSION,
                            "source_set_hash": source.source_set_hash,
                            "base_parameter_hash": source.base_parameter_hash,
                            "parameters": source.challenger_parameters.as_json_value(),
                            "reason_code": reason_code,
                            "attempt": attempts + 1,
                            "maximum_attempts": MAXIMUM_EVALUATION_FAILURES_PER_SOURCE,
                            "next_condition": "NEW_REPLAY_SOURCE_OR_EVALUATOR_VERSION",
                            "paper_authority": False,
                            "live_authority": False,
                        }
                    ),
                },
            )

    def persist(
        self,
        *,
        source: TrialInput,
        trial: ChallengerTrial,
        created_at: datetime,
    ) -> bool:
        if created_at.tzinfo is None or created_at.utcoffset() is None:
            raise ValueError("created_at must be timezone-aware.")
        if (
            trial.evaluator_version != EVALUATOR_VERSION
            or trial.source_set_hash != source.source_set_hash
            or trial.base_parameter_hash != source.base_parameter_hash
            or trial.challenger_parameter_hash != source.challenger_parameters.parameter_hash
        ):
            raise ValueError("Trial identity does not match its immutable source.")
        if not is_valid_trial_ordinal(source.valid_trial_ordinal):
            raise ValueError("Valid trial ordinal is outside the frozen-generation limit.")
        metrics = _governed_metrics(source, trial)
        evaluation_trial_hash = _evaluation_trial_hash(source, trial)
        record_hash = _trial_record_hash(source, trial)
        trial_id = uuid.uuid5(TRIAL_NAMESPACE, f"trial:{record_hash}")
        occurred_at = created_at.astimezone(UTC)
        with self._factory.begin() as session:
            inserted = session.execute(
                text(
                    """
                    INSERT INTO strategy_trials
                      (id, hypothesis_id, evaluator_version, data_cutoff,
                       source_set_hash, trial_hash, status, reason_codes,
                       metrics, promotable, complete, created_at)
                    VALUES
                      (:id, :hypothesis_id, :evaluator_version, :data_cutoff,
                       :source_set_hash, :trial_hash, :status,
                       CAST(:reason_codes AS jsonb), CAST(:metrics AS jsonb),
                       :promotable, true, :created_at)
                    ON CONFLICT ON CONSTRAINT
                      uq_strategy_trials_hypothesis_evaluator_cutoff
                    DO NOTHING
                    RETURNING id
                    """
                ),
                {
                    "id": trial_id,
                    "hypothesis_id": source.hypothesis_id,
                    "evaluator_version": trial.evaluator_version,
                    "data_cutoff": trial.data_cutoff,
                    "source_set_hash": trial.source_set_hash,
                    "trial_hash": record_hash,
                    "status": trial.status,
                    "reason_codes": _json(list(trial.reason_codes)),
                    "metrics": _json(metrics),
                    "promotable": trial.promotable,
                    "created_at": occurred_at,
                },
            ).scalar_one_or_none()
            if inserted is None:
                return False
            idempotency_key = f"strategy-trial:{record_hash}"
            session.execute(
                text(
                    """
                    INSERT INTO audit_events
                      (id, actor, action, entity_type, entity_id, event_data,
                       occurred_at, idempotency_key)
                    VALUES
                      (:id, 'system:deterministic-governor',
                       'STRATEGY_TRIAL_STORED', 'strategy_trial', :entity_id,
                       CAST(:event_data AS jsonb), :occurred_at, :idempotency_key)
                    ON CONFLICT (idempotency_key) DO NOTHING
                    """
                ),
                {
                    "id": uuid.uuid5(TRIAL_NAMESPACE, f"audit:{idempotency_key}"),
                    "entity_id": trial_id,
                    "event_data": _json(
                        {
                            "hypothesis_hash": source.hypothesis_hash,
                            "evaluation_trial_hash": evaluation_trial_hash,
                            "status": trial.status,
                            "promotable": trial.promotable,
                            "reason_codes": list(trial.reason_codes),
                            "data_cutoff": trial.data_cutoff.isoformat(),
                            "family_generation_id": source.family_generation_id,
                            "frozen_holdout_id": source.frozen_holdout_id,
                            "valid_trial_ordinal": source.valid_trial_ordinal,
                            "paper_authority": False,
                            "live_authority": False,
                        }
                    ),
                    "occurred_at": occurred_at,
                    "idempotency_key": idempotency_key,
                },
            )
            _append_trial_disposition(
                session, source=source, trial=trial, trial_id=trial_id,
                record_hash=record_hash, occurred_at=occurred_at,
            )
        return True


def _append_trial_disposition(
    session: Session,
    *,
    source: TrialInput,
    trial: ChallengerTrial,
    trial_id: uuid.UUID,
    record_hash: str,
    occurred_at: datetime,
) -> None:
    """W-01g: a terminal trial verdict is the hypothesis's disposition, in the
    same transaction as the verdict row (REJECTED with reason codes, or
    DEFERRED awaiting Shadow evidence when it qualifies for nomination)."""
    proposed_at: datetime = session.execute(
        text("SELECT created_at FROM strategy_hypotheses WHERE id = :id"),
        {"id": source.hypothesis_id},
    ).scalar_one()
    disposition, reason = trial_disposition(
        status=trial.status, promotable=trial.promotable, reason_codes=trial.reason_codes,
    )
    append_disposition(
        session,
        ResearchDisposition(
            proposal_id=str(source.hypothesis_id),
            proposal_source="HYPOTHESIS",
            proposed_at=min(proposed_at, occurred_at),
            disposition=disposition,
            reason=reason,
            reviewer=GOVERNOR_REVIEWER,
            recorded_at=occurred_at,
            idempotency_key=f"research-disposition:strategy-trial:{record_hash}",
            strategy_hash=source.challenger_parameters.parameter_hash,
            data_hash=source.source_set_hash,
            evidence_ref=f"strategy_trials:{trial_id}",
        ),
    )


def run_trial_cycle(
    *,
    settings: Settings,
    repository: TrialRepository,
    now: datetime,
) -> TrialCycleResult:
    if not settings.strategy_trial_enabled:
        return TrialCycleResult("IDLE", ("STRATEGY_TRIAL_DISABLED",))
    source: TrialInput | None = None
    evaluation_finished = False
    try:
        source = repository.next_input(evaluator_version=EVALUATOR_VERSION)
        if source is None:
            return TrialCycleResult(
                "IDLE",
                getattr(repository, "wait_reasons", ()) or ("NO_PENDING_STRATEGY_HYPOTHESIS",),
            )
        replay_trial = evaluate_challenger(
            bars_by_symbol=source.bars_by_symbol,
            symbol_buckets=source.symbol_buckets,
            base_parameters=source.base_parameters,
            challenger_parameters=source.challenger_parameters,
            source_set_hash=source.source_set_hash,
            base_parameter_hash=source.base_parameter_hash,
        )
        if replay_trial.evaluator_version != REPLAY_EVALUATOR_VERSION:
            raise RuntimeError("Replay evaluator identity changed unexpectedly.")
        trial = _govern_replay_verdict(source, replay_trial)
        evaluation_finished = True
        created = repository.persist(source=source, trial=trial, created_at=now)
        return TrialCycleResult(
            "COMPLETE" if created else "IDLE",
            trial.reason_codes if created else ("STRATEGY_TRIAL_ALREADY_PERSISTED",),
            trial_created=created,
            trial_hash=_trial_record_hash(source, trial) if created else None,
            promotable=trial.promotable if created else False,
            trials_created=1 if created else 0,
        )
    except Exception as error:
        reason_code = f"STRATEGY_TRIAL_{type(error).__name__.upper()}"
        if source is None:
            _LOGGER.error(
                "STRATEGY_TRIAL_FAILED_CLOSED reason=%s; failed before a trial input "
                "was loaded, so the failure could not be recorded.",
                reason_code, exc_info=True,
            )
        else:
            _LOGGER.error(
                "STRATEGY_TRIAL_FAILED_CLOSED reason=%s hypothesis_id=%s; nothing persisted.",
                reason_code, source.hypothesis_id, exc_info=True,
            )
        recorder = getattr(repository, "record_evaluation_failure", None)
        if source is not None and not evaluation_finished and callable(recorder):
            try:
                recorder(source=source, reason_code=reason_code, occurred_at=now)
            except Exception:
                _LOGGER.error(
                    "STRATEGY_TRIAL_FAILED_CLOSED reason=%s error_reason=%s; the "
                    "failure record could not be written.",
                    "TRIAL_RECOVERY_AUDIT_UNAVAILABLE", reason_code, exc_info=True,
                )
                return TrialCycleResult(
                    "FAILED_CLOSED", (reason_code, "TRIAL_RECOVERY_AUDIT_UNAVAILABLE")
                )
        return TrialCycleResult(
            "FAILED_CLOSED",
            (f"STRATEGY_TRIAL_{type(error).__name__.upper()}",),
        )


def run_trial_batch(
    *,
    settings: Settings,
    repository: TrialRepository,
    now: datetime,
    limit: int = MAXIMUM_TRIALS_PER_GOVERNOR_CYCLE,
) -> TrialCycleResult:
    """Drain a bounded number of pending hypotheses without polling delay."""
    if limit <= 0:
        raise ValueError("Trial batch limit must be positive.")
    created: list[TrialCycleResult] = []
    for _ in range(limit):
        result = run_trial_cycle(settings=settings, repository=repository, now=now)
        if result.status == "COMPLETE":
            created.append(result)
            continue
        if result.status == "FAILED_CLOSED":
            return TrialCycleResult(
                status="FAILED_CLOSED",
                reason_codes=result.reason_codes,
                trial_created=bool(created),
                trial_hash=created[-1].trial_hash if created else None,
                promotable=any(item.promotable for item in created),
                trials_created=len(created),
            )
        if not created:
            return result
        last = created[-1]
        return TrialCycleResult(
            status="COMPLETE",
            reason_codes=last.reason_codes,
            trial_created=True,
            trial_hash=last.trial_hash,
            promotable=any(item.promotable for item in created),
            trials_created=len(created),
        )
    last = created[-1]
    return TrialCycleResult(
        status="COMPLETE",
        reason_codes=last.reason_codes,
        trial_created=True,
        trial_hash=last.trial_hash,
        promotable=any(item.promotable for item in created),
        trials_created=len(created),
        batch_limit_reached=True,
    )


def build_trial_runtime(settings: Settings) -> PostgresTrialRepository:
    return PostgresTrialRepository(build_session_factory(settings))


def is_valid_trial_ordinal(value: object) -> bool:
    return type(value) is int and 1 <= value <= MAXIMUM_VALID_TRIALS_PER_GENERATION


def _next_valid_trial_ordinal(completed_trials: int) -> int | None:
    if type(completed_trials) is not int or completed_trials < 0:
        raise ValueError("Completed valid trial count must be non-negative.")
    if completed_trials > MAXIMUM_VALID_TRIALS_PER_GENERATION:
        raise RuntimeError("Frozen Challenger generation exceeded its trial limit.")
    if completed_trials == MAXIMUM_VALID_TRIALS_PER_GENERATION:
        return None
    return completed_trials + 1


def _trial_record_hash(source: TrialInput, trial: ChallengerTrial) -> str:
    """Bind one deterministic replay verdict to its immutable hypothesis.

    Distinct OpenAI hypotheses can legitimately propose identical parameter
    sets.  The replay evidence hash is then identical, but each hypothesis
    still needs its own append-only verdict row and foreign-key lineage.
    """
    return hashlib.sha256(
        _json(
            {
                "hypothesis_hash": source.hypothesis_hash,
                "evaluation_trial_hash": _evaluation_trial_hash(source, trial),
            }
        ).encode("utf-8")
    ).hexdigest()


def _govern_replay_verdict(source: TrialInput, replay_trial: ChallengerTrial) -> ChallengerTrial:
    """Upgrade replay evidence into a v5 fail-closed governance verdict."""
    reasons = set(replay_trial.reason_codes)
    for prefix, metrics in (
        ("WALK_FORWARD", replay_trial.challenger.walk_forward),
        ("HOLDOUT", replay_trial.challenger.holdout),
    ):
        reason = f"{prefix}_PROFIT_FACTOR_BELOW_MINIMUM"
        if (
            reason in reasons
            and metrics.losing_trades == 0
            and metrics.winning_trades > 0
            and metrics.average_r is not None
            and metrics.average_r > 0
        ):
            reasons.remove(reason)
    comparison = source.paper_shadow_comparison
    paper_return = None if comparison is None else comparison.paper_average_gross_return
    shadow_return = None if comparison is None else comparison.shadow_average_close_return
    current_calibration_complete = (
        source.current_champion_calibration is not None
        and source.current_champion_calibration.get("complete") is True
    )
    evidence_incomplete = False
    if source.evidence_mode == "BOUNDED_RESEARCH_REPLAY":
        reasons.add("BOUNDED_RESEARCH_REPLAY_NON_PROMOTABLE")
        evidence_incomplete = True
    if source.evidence_mode == "EARLY_DIAGNOSTIC_REPLAY":
        reasons.add("EARLY_DIAGNOSTIC_REPLAY_NON_PROMOTABLE")
        evidence_incomplete = True
    if source.evidence_mode == "EXECUTION_DIAGNOSTIC_REPLAY":
        reasons.add("EXECUTION_DIAGNOSTIC_REPLAY_NON_PROMOTABLE")
        evidence_incomplete = True
    if source.evidence_mode == "ELAPSED_EVIDENCE" and not current_calibration_complete:
        reasons.add("CURRENT_CHAMPION_CALIBRATION_MISSING")
        evidence_incomplete = True
    if comparison is not None and not comparison.complete:
        reasons.add("CHALLENGER_PAPER_SHADOW_COMPARISON_INCOMPLETE")
        evidence_incomplete = True
    elif comparison is not None:
        assert paper_return is not None
        assert shadow_return is not None
        if paper_return <= 0:
            reasons.add("PAPER_OBSERVED_RETURN_NOT_POSITIVE")
        if shadow_return <= 0:
            reasons.add("SHADOW_ACCEPTED_RETURN_NOT_POSITIVE")
    if (
        evidence_incomplete
        or reasons.intersection(PORTFOLIO_REPLAY_CAPABILITY_REASONS)
        or any(reason.startswith("INSUFFICIENT_") for reason in reasons)
    ):
        status = "INCOMPLETE"
    elif reasons:
        status = "REJECTED"
    else:
        status = "QUALIFIED"
    return replace(
        replay_trial,
        evaluator_version=EVALUATOR_VERSION,
        status=status,
        promotable=status == "QUALIFIED",
        reason_codes=tuple(sorted(reasons)),
    )


def _governed_metrics(source: TrialInput, trial: ChallengerTrial) -> dict[str, Any]:
    comparison = source.paper_shadow_comparison
    metrics = trial.metrics_value()
    metrics["data_window"] = _data_window_metrics(source, trial)
    metrics["governance"] = {
        "schema_version": TRIAL_GOVERNANCE_SCHEMA_VERSION,
        "family": "trend_pullback_v1",
        "evidence_mode": source.evidence_mode,
        "family_generation_id": source.family_generation_id,
        "frozen_holdout_id": source.frozen_holdout_id,
        "valid_trial_ordinal": source.valid_trial_ordinal,
        "current_champion_calibration": (
            None
            if source.current_champion_calibration is None
            else dict(source.current_champion_calibration)
        ),
        "challenger_paper_shadow_comparison": (
            None
            if comparison is None
            else {
                "paper_closed_trades": comparison.paper_closed_trades,
                "shadow_observations": comparison.shadow_observations,
                "matched_horizon_sessions": 10,
                "paper_average_gross_return": (
                    None
                    if comparison.paper_average_gross_return is None
                    else str(comparison.paper_average_gross_return)
                ),
                "shadow_average_close_return": (
                    None
                    if comparison.shadow_average_close_return is None
                    else str(comparison.shadow_average_close_return)
                ),
                "return_delta": (
                    None if comparison.return_delta is None else str(comparison.return_delta)
                ),
                "evidence_hash": comparison.evidence_hash,
                "complete": comparison.complete,
            }
        ),
        "paper_authority": False,
        "live_authority": False,
    }
    return metrics


def _data_window_metrics(source: TrialInput, trial: ChallengerTrial) -> dict[str, object]:
    """Report evaluator-produced effective windows, never count warmup as evidence."""
    sessions = tuple(bar.session for bar in source.bars_by_symbol["SPY"])
    cursor = STRATEGY_LOOKBACK_SESSIONS - 1
    windows: dict[str, object] = {}
    for name in ("development", "walk_forward", "holdout"):
        count = getattr(trial.challenger, name).signal_sessions
        dates = sessions[cursor : cursor + count]
        windows[name] = {
            "signal_sessions": count,
            "first_signal_session": dates[0].isoformat() if dates else None,
            "last_signal_session": dates[-1].isoformat() if dates else None,
        }
        cursor += count
    return {
        "schema_version": "trial-effective-window-v1",
        "aligned_bar_sessions": len(sessions),
        "first_bar_session": sessions[0].isoformat(),
        "data_cutoff": source.data_cutoff.isoformat(),
        "warmup_bar_sessions": STRATEGY_LOOKBACK_SESSIONS,
        "pre_signal_bar_sessions": STRATEGY_LOOKBACK_SESSIONS - 1,
        "effective_signal_sessions": trial.challenger.all_periods.signal_sessions,
        "forward_outcome_bar_sessions": len(sessions) - cursor,
        "windows": windows,
        "frozen_holdout_id": source.frozen_holdout_id,
        "point_in_time_membership_proven": False,
        "limitations": ["CURRENT_RELEASE_MEMBERSHIP_APPLIED_RETROSPECTIVELY"],
    }


def _evaluation_trial_hash(source: TrialInput, trial: ChallengerTrial) -> str:
    return _hash_json(
        {
            "source_set_hash": trial.source_set_hash,
            "metrics": _governed_metrics(source, trial),
        }
    )


def _base_parameters(row: Mapping[str, Any]) -> TrendPullbackParameters:
    stored = row["base_parameters"]
    if stored is None:
        identity = (
            str(row["base_strategy_version"]),
            str(row["base_parameter_hash"]),
        )
        if (
            str(row["base_strategy_id"]) != STRATEGY_ID
            or identity not in SUPPORTED_BASELINE_IDENTITIES
        ):
            raise RuntimeError("Base strategy parameters are unavailable.")
        return DEFAULT_PARAMETERS
    if not isinstance(stored, dict):
        raise RuntimeError("Stored base strategy parameters are invalid.")
    return TrendPullbackParameters.from_mapping(stored)


def _frozen_generation_context(
    session: Session, *, evaluator_version: str, data_cutoff: date
) -> tuple[date, str, str, int] | None:
    rows = tuple(
        session.execute(
            text(
                """
                WITH active_paper AS (
                  SELECT strategy.strategy_id, strategy.version,
                         strategy.parameter_hash
                  FROM paper_strategy_activation_events activation
                  JOIN strategy_versions strategy
                    ON strategy.id = activation.strategy_version_id
                  ORDER BY activation.occurred_at DESC, activation.id DESC
                  LIMIT 1
                )
                SELECT trial.data_cutoff, trial.source_set_hash,
                       trial.metrics->'governance'->>'frozen_holdout_id'
                         AS frozen_holdout_id
                FROM strategy_trials trial
                JOIN strategy_hypotheses hypothesis
                  ON hypothesis.id = trial.hypothesis_id
                JOIN active_paper active
                  ON active.strategy_id = hypothesis.base_strategy_id
                 AND active.version = hypothesis.base_strategy_version
                 AND active.parameter_hash = hypothesis.base_parameter_hash
                WHERE trial.evaluator_version = :evaluator_version
                  AND trial.data_cutoff = :data_cutoff
                ORDER BY trial.created_at, trial.id
                """
            ),
            {
                "evaluator_version": evaluator_version,
                "data_cutoff": data_cutoff,
            },
        ).mappings()
    )
    if not rows:
        return None
    first = rows[0]
    cutoff = first["data_cutoff"]
    if not isinstance(cutoff, date):
        raise RuntimeError("Frozen Challenger data cutoff is invalid.")
    source_hash = _digest(first["source_set_hash"], "frozen source set hash")
    holdout_id = _digest(first["frozen_holdout_id"], "frozen holdout id")
    if any(
        row["data_cutoff"] != cutoff
        or row["source_set_hash"] != source_hash
        or row["frozen_holdout_id"] != holdout_id
        for row in rows
    ):
        raise RuntimeError("Challenger generation contains mixed holdout evidence.")
    return cutoff, source_hash, holdout_id, len(rows)


def _current_champion_calibration(
    row: Mapping[str, Any],
) -> dict[str, object] | None:
    report = row.get("source_report")
    if not isinstance(report, dict):
        return None
    evidence = report.get("strategy_trial_evidence")
    if not isinstance(evidence, dict):
        return None
    expected_keys = {
        "schema_version",
        "scope",
        "strategy_id",
        "strategy_version",
        "paper_complete_closed_trades",
        "paper_average_gross_return",
        "shadow_horizon_sessions",
        "shadow_accepted_observations",
        "shadow_average_close_return",
        "evidence_hash",
    }
    if (
        set(evidence) != expected_keys
        or evidence.get("schema_version") != "champion-paper-shadow-calibration-v1"
        or evidence.get("scope") != "CURRENT_CHAMPION_PAPER_AND_ACCEPTED_SHADOW"
        or evidence.get("strategy_id") != row.get("base_strategy_id")
        or evidence.get("strategy_version") != row.get("base_strategy_version")
        or evidence.get("shadow_horizon_sessions") != 10
    ):
        return None
    stored_hash = evidence.get("evidence_hash")
    unhashed = {key: value for key, value in evidence.items() if key != "evidence_hash"}
    if not isinstance(stored_hash, str) or stored_hash != _hash_json(unhashed):
        return None
    paper_closed = evidence.get("paper_complete_closed_trades")
    shadow_observations = evidence.get("shadow_accepted_observations")
    if (
        type(paper_closed) is not int
        or paper_closed < 0
        or type(shadow_observations) is not int
        or shadow_observations < 0
    ):
        return None
    try:
        paper_return = _optional_decimal(evidence.get("paper_average_gross_return"))
        shadow_return = _optional_decimal(evidence.get("shadow_average_close_return"))
    except (ArithmeticError, ValueError):
        return None
    return {
        "scope": "CURRENT_CHAMPION_PAPER_AND_ACCEPTED_SHADOW",
        "paper_closed_trades": paper_closed,
        "shadow_observations": shadow_observations,
        "matched_horizon_sessions": 10,
        "paper_average_gross_return": (None if paper_return is None else str(paper_return)),
        "shadow_average_close_return": (None if shadow_return is None else str(shadow_return)),
        "return_delta": (
            None
            if paper_return is None or shadow_return is None
            else str(paper_return - shadow_return)
        ),
        "evidence_hash": stored_hash,
        "complete": (
            paper_closed > 0
            and shadow_observations > 0
            and paper_return is not None
            and shadow_return is not None
        ),
        "qualifies_challenger": False,
    }


def _optional_decimal(value: object) -> Decimal | None:
    if value is None:
        return None
    parsed = Decimal(str(value))
    if not parsed.is_finite():
        raise ValueError("Comparison return must be finite.")
    return parsed


def _load_replay_bars(
    session: Session,
    *,
    data_cutoff: date | None = None,
) -> _LoadedReplaySource:
    active = (
        session.execute(
            text(
                """
                SELECT strategy.id AS strategy_version_id,
                       strategy.strategy_id, strategy.version,
                       strategy.parameter_hash, strategy.code_hash,
                       activation.paper_authority, activation.live_authority
                FROM paper_strategy_activation_events activation
                JOIN strategy_versions strategy
                  ON strategy.id = activation.strategy_version_id
                ORDER BY activation.occurred_at DESC, activation.id DESC
                LIMIT 1
                """
            )
        )
        .mappings()
        .one_or_none()
    )
    if (
        active is None
        or active["paper_authority"] is not True
        or active["live_authority"] is not False
        or not active["strategy_id"]
        or not active["version"]
    ):
        raise RuntimeError("Active Paper strategy authority is unavailable.")

    # Only a full research population is replay evidence: a legacy release with
    # all 100 members, or a W-34 wide release under its complete-release rule
    # (a short wide pool counts when the rule holds). A complete release with
    # fewer members (e.g. a core-only catch-up cut) is skipped in favour of the
    # latest full one; the selected row is still validated fail-closed (hash,
    # authority, coverage, tiers, core and member checks below).
    release = (
        session.execute(
            text(
                f"""
                SELECT id, policy_version, signal_session,
                       base_universe_version, target_size, core_count,
                       dynamic_count, decision_hash, selection_snapshot,
                       paper_authority, live_authority, complete, operational_usable
                FROM paper_universe_releases release
                WHERE {research_population_sql("release")}
                  AND paper_authority = true
                  AND live_authority = false
                  AND (CAST(:data_cutoff AS date) IS NULL
                       OR signal_session <= CAST(:data_cutoff AS date))
                ORDER BY signal_session DESC, created_at DESC, id DESC
                LIMIT 1
                """
            ),
            {"data_cutoff": data_cutoff},
        )
        .mappings()
        .one_or_none()
    )
    if release is None:
        raise RuntimeError("A complete Paper universe release is unavailable.")
    release_session = release["signal_session"]
    release_snapshot = release["selection_snapshot"]
    try:
        target_size = universe_policy_for_version(release["policy_version"]).target_size
    except ValueError as error:
        raise RuntimeError("Paper universe release policy is unknown.") from error
    if (
        not isinstance(release_session, date)
        or release["policy_version"] not in SUPPORTED_UNIVERSE_POLICIES
        or release["target_size"] != target_size
        or release["core_count"] != REVIEWED_CORE_UNIVERSE_SIZE
        or release["paper_authority"] is not True
        or release["live_authority"] is not False
        or not research_release_complete(release)
        or not research_population_complete(release)
        or not isinstance(release_snapshot, dict)
        or _hash_json(release_snapshot)
        != _digest(release["decision_hash"], "Paper universe decision hash")
    ):
        raise RuntimeError("Paper universe release evidence is incomplete or invalid.")
    core_symbols_raw = release_snapshot.get("core_symbols")
    dynamic_members_raw = release_snapshot.get("dynamic_members")
    if (
        release_snapshot.get("schema_version") != "1.0"
        or release_snapshot.get("policy_version") != release["policy_version"]
        or release_snapshot.get("signal_session") != release_session.isoformat()
        or release_snapshot.get("base_universe_version") != release["base_universe_version"]
        or release_snapshot.get("target_size") != target_size
        or release_snapshot.get("paper_authority") is not True
        or release_snapshot.get("live_authority") is not False
        or not isinstance(core_symbols_raw, list)
        or len(core_symbols_raw) != REVIEWED_CORE_UNIVERSE_SIZE
        or not isinstance(dynamic_members_raw, list)
        or len(dynamic_members_raw) != release["dynamic_count"]
    ):
        raise RuntimeError("Paper universe release snapshot is incomplete or invalid.")
    core_symbols = tuple(str(symbol) for symbol in core_symbols_raw)
    dynamic_symbols: list[str] = []
    dynamic_identities: set[tuple[uuid.UUID, uuid.UUID]] = set()
    for member in dynamic_members_raw:
        if not isinstance(member, dict):
            raise RuntimeError("Paper universe dynamic member evidence is invalid.")
        symbol = member.get("symbol")
        rank = member.get("liquidity_rank")
        identity = (
            _uuid(member.get("nomination_id"), "nomination id"),
            _uuid(member.get("assessment_id"), "assessment id"),
        )
        if (
            not isinstance(symbol, str)
            or symbol != symbol.strip().upper()
            or not symbol
            or type(rank) is not int
            or rank < 1
            or identity in dynamic_identities
        ):
            raise RuntimeError("Paper universe dynamic member evidence is invalid.")
        dynamic_identities.add(identity)
        dynamic_symbols.append(symbol)
    member_symbols = (*core_symbols, *dynamic_symbols)
    member_count = release["core_count"] + release["dynamic_count"]
    if (
        len(member_symbols) != member_count
        or len(set(member_symbols)) != member_count
        or any(symbol != symbol.strip().upper() or not symbol for symbol in member_symbols)
        or not {"QQQ", "XLK"}.issubset(member_symbols)
        or "SPY" in member_symbols
    ):
        raise RuntimeError("Paper universe release members are incomplete or invalid.")

    evaluation_rows = (
        session.execute(
            text(
                """
            SELECT evaluation.id, instrument.symbol, evaluation.input_hash,
                   evaluation.decision_hash, evaluation.status,
                   evaluation.decision_snapshot, evaluation.created_at
            FROM strategy_evaluations evaluation
            JOIN instruments instrument
              ON instrument.id = evaluation.instrument_id
            WHERE evaluation.strategy_version_id = :strategy_version_id
              AND evaluation.signal_session = :signal_session
              AND instrument.symbol = ANY(CAST(:symbols AS text[]))
            ORDER BY instrument.symbol
            """
            ),
            {
                "strategy_version_id": active["strategy_version_id"],
                "signal_session": release_session,
                "symbols": sorted(member_symbols),
            },
        )
        .mappings()
        .all()
    )
    if len(evaluation_rows) != member_count:
        raise RuntimeError("Paper universe evaluation evidence is incomplete.")
    observed_as_of = max(row["created_at"] for row in evaluation_rows)
    if (
        not isinstance(observed_as_of, datetime)
        or observed_as_of.tzinfo is None
        or observed_as_of.utcoffset() is None
    ):
        raise RuntimeError("Replay observation cutoff is invalid.")
    expected_universe_version = f"{release['policy_version']}:{release['decision_hash'][:12]}"
    symbol_buckets: dict[str, str] = {}
    evaluation_evidence: list[dict[str, object]] = []
    evaluation_bar_hashes: dict[str, tuple[str, ...]] = {}
    for row in evaluation_rows:
        symbol = str(row["symbol"])
        snapshot = row["decision_snapshot"]
        if symbol in symbol_buckets or not isinstance(snapshot, dict):
            raise RuntimeError("Paper universe evaluation evidence is invalid.")
        features = snapshot.get("features")
        universe = features.get("universe") if isinstance(features, dict) else None
        bucket = universe.get("bucket") if isinstance(universe, dict) else None
        bar_hashes_raw = snapshot.get("bar_content_hashes")
        decision_hash = _digest(row["decision_hash"], "evaluation decision hash")
        input_hash = _digest(row["input_hash"], "evaluation input hash")
        if (
            symbol not in member_symbols
            or snapshot.get("schema_version") != "1.0"
            or snapshot.get("strategy_id") != active["strategy_id"]
            or snapshot.get("strategy_version") != active["version"]
            or snapshot.get("parameter_hash") != active["parameter_hash"]
            or snapshot.get("code_hash") != active["code_hash"]
            or row["status"] not in {"ACCEPTED", "REJECTED", "CAPACITY_SKIPPED"}
            or snapshot.get("status") != row["status"]
            or _hash_json(snapshot) != decision_hash
            or not isinstance(universe, dict)
            or universe.get("version") != expected_universe_version
            or not isinstance(bucket, str)
            or not bucket
            or bucket != bucket.strip().lower()
            or not isinstance(bar_hashes_raw, list)
            or len(bar_hashes_raw) != CHAMPION_EVALUATION_LINEAGE_SESSIONS
        ):
            raise RuntimeError("Paper universe evaluation evidence is invalid.")
        bar_hashes = tuple(
            _digest(value, "evaluation bar content hash") for value in bar_hashes_raw
        )
        if input_hash != _hash_json(
            {
                "bar_content_hashes": list(bar_hashes),
                "effective_regime": snapshot.get("effective_regime"),
                "strategy_id": active["strategy_id"],
                "strategy_version": active["version"],
            }
        ):
            raise RuntimeError("Paper universe evaluation input lineage is invalid.")
        symbol_buckets[symbol] = bucket
        evaluation_bar_hashes[symbol] = bar_hashes
        evaluation_evidence.append(
            {
                "symbol": symbol,
                "evaluation_id": str(row["id"]),
                "input_hash": input_hash,
                "decision_hash": decision_hash,
                "bucket": bucket,
            }
        )
    if set(symbol_buckets) != set(member_symbols):
        raise RuntimeError("Paper universe evaluation coverage is incomplete.")

    symbols = tuple(sorted({"SPY", *member_symbols}))
    rows = (
        session.execute(
            text(
                """
            WITH available AS (
              SELECT bar.instrument_id, bar.session_date, bar.open, bar.high,
                     bar.low, bar.close, bar.volume, bar.raw_content_hash,
                     bar.ingested_at AS observed_at
              FROM daily_bars bar
              WHERE bar.quality_status = 'VALID'
                AND bar.is_complete = true
              UNION ALL
              SELECT revision.instrument_id, revision.session_date,
                     revision.open, revision.high, revision.low, revision.close,
                     revision.volume, revision.raw_content_hash,
                     revision.observed_at
              FROM daily_bar_revisions revision
            )
            SELECT instrument.symbol, available.session_date, available.open,
                   available.high, available.low, available.close,
                   available.volume, available.raw_content_hash,
                   available.observed_at
            FROM available
            JOIN instruments instrument
              ON instrument.id = available.instrument_id
            WHERE instrument.symbol = ANY(CAST(:symbols AS text[]))
              AND available.session_date <= :release_session
            ORDER BY instrument.symbol, available.session_date,
                     available.observed_at, available.raw_content_hash
            """
            ),
            {"symbols": list(symbols), "release_session": release_session},
        )
        .mappings()
        .all()
    )
    grouped = _resolve_replay_bar_versions(
        [dict(row) for row in rows],
        symbols=symbols,
        evaluation_bar_hashes=evaluation_bar_hashes,
        observed_as_of=observed_as_of,
    )
    if set(grouped) != set(symbols):
        raise RuntimeError("Replay bars are missing for one or more release symbols.")
    raw_common_sessions: set[object] = set.intersection(
        *(set(row["session_date"] for row in grouped[symbol]) for symbol in symbols)
    )
    if not all(isinstance(value, date) for value in raw_common_sessions):
        raise RuntimeError("Stored replay sessions are invalid.")
    common_sessions = {cast(date, value) for value in raw_common_sessions}
    ordered_sessions = tuple(sorted(common_sessions))[-MAXIMUM_REPLAY_SESSIONS:]
    if len(ordered_sessions) < 252:
        raise RuntimeError("Replay requires 252 aligned complete sessions.")
    if ordered_sessions[-1] != release_session:
        raise RuntimeError("Replay bars do not reach the Paper universe release session.")
    selected_sessions = set(ordered_sessions)
    bars_by_symbol: dict[str, tuple[DailyBar, ...]] = {}
    hash_evidence: list[dict[str, str]] = []
    for symbol in symbols:
        selected = [row for row in grouped[symbol] if row["session_date"] in selected_sessions]
        if len(selected) != len(ordered_sessions):
            raise RuntimeError("Replay bars are not uniquely session-aligned.")
        bars_by_symbol[symbol] = tuple(
            DailyBar(
                session=row["session_date"],
                open=Decimal(row["open"]),
                high=Decimal(row["high"]),
                low=Decimal(row["low"]),
                close=Decimal(row["close"]),
                volume=Decimal(row["volume"]),
            )
            for row in selected
        )
        for bar_row in selected:
            digest = _digest(bar_row["raw_content_hash"], "bar content hash")
            hash_evidence.append(
                {
                    "symbol": symbol,
                    "session": str(bar_row["session_date"]),
                    "raw_content_hash": digest,
                }
            )
        if symbol in evaluation_bar_hashes:
            observed = tuple(
                _digest(row["raw_content_hash"], "bar content hash")
                for row in selected[-CHAMPION_EVALUATION_LINEAGE_SESSIONS:]
            )
            if observed != evaluation_bar_hashes[symbol]:
                raise RuntimeError("Replay bars do not match immutable evaluation lineage.")
    return _LoadedReplaySource(
        bars_by_symbol=bars_by_symbol,
        symbol_buckets=symbol_buckets,
        source_set_hash=_hash_json(
            {
                "schema_version": "trial-replay-source-v5",
                "observed_as_of": observed_as_of,
                "strategy_id": active["strategy_id"],
                "strategy_version": active["version"],
                "paper_universe_release": {
                    "id": str(release["id"]),
                    "signal_session": release_session,
                    "decision_hash": release["decision_hash"],
                    "members": list(member_symbols),
                },
                "evaluations": evaluation_evidence,
                "bars": hash_evidence,
                "symbol_buckets": sorted(symbol_buckets.items()),
            }
        ),
        strategy_id=str(active["strategy_id"]),
        strategy_version=str(active["version"]),
    )


def _resolve_replay_bar_versions(
    rows: Iterable[Mapping[str, Any]],
    *,
    symbols: Sequence[str],
    evaluation_bar_hashes: Mapping[str, tuple[str, ...]],
    observed_as_of: datetime | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Resolve one deterministic bar version per symbol/session.

    The evaluated 252-session window is immutable and therefore selects the
    exact base/revision hash bound by the evaluation. Earlier replay history and
    the SPY regime sensor select the most recent fact available at the frozen
    evaluation observation cutoff, never a correction learned afterward.
    """
    if observed_as_of is not None and (
        observed_as_of.tzinfo is None or observed_as_of.utcoffset() is None
    ):
        raise ValueError("Replay observation cutoff must be timezone-aware.")
    expected_symbols = set(symbols)
    versions: dict[str, dict[date, list[dict[str, Any]]]] = defaultdict(lambda: defaultdict(list))
    identities: set[tuple[str, date, str]] = set()
    for raw_row in rows:
        row = dict(raw_row)
        symbol = row.get("symbol")
        session_date = row.get("session_date")
        observed_at = row.get("observed_at")
        if (
            not isinstance(symbol, str)
            or symbol not in expected_symbols
            or not isinstance(session_date, date)
            or not isinstance(observed_at, datetime)
            or observed_at.tzinfo is None
            or observed_at.utcoffset() is None
        ):
            raise RuntimeError("Stored replay bar revision evidence is invalid.")
        if observed_as_of is not None and observed_at > observed_as_of:
            continue
        raw_hash = _digest(row.get("raw_content_hash"), "bar content hash")
        identity = (symbol, session_date, raw_hash)
        if identity in identities:
            raise RuntimeError("Stored replay bar revision identity is duplicated.")
        identities.add(identity)
        row["raw_content_hash"] = raw_hash
        versions[symbol][session_date].append(row)
    if set(versions) != expected_symbols:
        raise RuntimeError("Replay bars are missing for one or more release symbols.")

    resolved: dict[str, list[dict[str, Any]]] = {}
    for symbol in symbols:
        by_session = versions[symbol]
        ordered_sessions = sorted(by_session)
        expected_hashes = evaluation_bar_hashes.get(symbol)
        bound_hash_by_session: dict[date, str] = {}
        if expected_hashes is not None:
            if len(ordered_sessions) < CHAMPION_EVALUATION_LINEAGE_SESSIONS:
                raise RuntimeError("Replay requires complete evaluation-bound history.")
            bound_sessions = ordered_sessions[-CHAMPION_EVALUATION_LINEAGE_SESSIONS:]
            bound_hash_by_session = dict(zip(bound_sessions, expected_hashes, strict=True))
        selected: list[dict[str, Any]] = []
        for session_date in ordered_sessions:
            candidates = by_session[session_date]
            expected_hash = bound_hash_by_session.get(session_date)
            if expected_hash is None:
                chosen = max(
                    candidates,
                    key=lambda item: (
                        cast(datetime, item["observed_at"]),
                        str(item["raw_content_hash"]),
                    ),
                )
            else:
                matching = [
                    item for item in candidates if item["raw_content_hash"] == expected_hash
                ]
                if len(matching) != 1:
                    raise RuntimeError("Replay bars do not match immutable evaluation lineage.")
                chosen = matching[0]
            selected.append(chosen)
        if len({row["session_date"] for row in selected}) != len(selected):
            raise RuntimeError("Replay bars are not uniquely session-aligned.")
        resolved[symbol] = selected
    return resolved


def _uuid(value: object, name: str) -> uuid.UUID:
    if isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError, AttributeError) as error:
        raise RuntimeError(f"Stored {name} is invalid.") from error


def _digest(value: object, name: str) -> str:
    digest = str(value)
    if len(digest) != 64 or any(character not in "0123456789abcdef" for character in digest):
        raise RuntimeError(f"Stored {name} is invalid.")
    return digest


def _json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _hash_json(value: object) -> str:
    return hashlib.sha256(_json(value).encode()).hexdigest()
