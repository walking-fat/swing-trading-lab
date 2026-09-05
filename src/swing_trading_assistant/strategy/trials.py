"""Deterministic, append-only Challenger trial orchestration."""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from collections import defaultdict
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, Protocol, cast

from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from swing_trading_assistant.config import Settings
from swing_trading_assistant.database import build_session_factory
from swing_trading_assistant.strategy.backtest import (
    EVALUATOR_VERSION,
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

TRIAL_NAMESPACE = uuid.UUID("8d3f8080-604f-4bc6-b762-83cc9a330748")
MAXIMUM_REPLAY_SESSIONS = 756
MAXIMUM_TRIALS_PER_GOVERNOR_CYCLE = 8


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
    source_set_hash: str


@dataclass(frozen=True, slots=True)
class TrialCycleResult:
    status: str
    reason_codes: tuple[str, ...]
    trial_created: bool = False
    trial_hash: str | None = None
    promotable: bool = False
    trials_created: int = 0
    batch_limit_reached: bool = False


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

    def next_input(self, *, evaluator_version: str) -> TrialInput | None:
        with self._factory() as session:
            has_candidate = session.execute(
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
                      JOIN active_paper active
                        ON active.strategy_id = hypothesis.base_strategy_id
                       AND active.version = hypothesis.base_strategy_version
                       AND active.parameter_hash = hypothesis.base_parameter_hash
                      WHERE active.paper_authority = true
                        AND active.live_authority = false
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
                              SELECT qualified.status = 'INCOMPLETE'
                                     OR (
                                       qualified.status = 'QUALIFIED'
                                       AND qualified.promotable = true
                                     )
                              FROM strategy_trials qualified
                              JOIN strategy_hypotheses qualified_hypothesis
                                ON qualified_hypothesis.id =
                                   qualified.hypothesis_id
                              WHERE qualified.evaluator_version = :evaluator_version
                                AND qualified_hypothesis.base_strategy_id =
                                      hypothesis.base_strategy_id
                                AND qualified_hypothesis.base_strategy_version =
                                      hypothesis.base_strategy_version
                                AND qualified_hypothesis.base_parameter_hash =
                                      hypothesis.base_parameter_hash
                                AND qualified_hypothesis.hypothesis->'parameters' =
                                      hypothesis.hypothesis->'parameters'
                              ORDER BY qualified.data_cutoff DESC,
                                       qualified.created_at DESC,
                                       qualified.id DESC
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
            bars_by_symbol, source_set_hash = _load_replay_bars(session)
            data_cutoff = next(iter(bars_by_symbol.values()))[-1].session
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
                    SELECT hypothesis.id, hypothesis.hypothesis_hash,
                           hypothesis.base_strategy_id,
                           hypothesis.base_strategy_version,
                           hypothesis.base_parameter_hash,
                           hypothesis.hypothesis,
                           strategy.id AS strategy_version_id,
                           parameters.parameters AS base_parameters
                    FROM strategy_hypotheses hypothesis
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
                                SELECT qualified.status = 'INCOMPLETE'
                                       OR (
                                         qualified.status = 'QUALIFIED'
                                         AND qualified.promotable = true
                                       )
                                FROM strategy_trials qualified
                                JOIN strategy_hypotheses qualified_hypothesis
                                  ON qualified_hypothesis.id =
                                     qualified.hypothesis_id
                                WHERE qualified.evaluator_version = :evaluator_version
                                  AND qualified_hypothesis.base_strategy_id =
                                        hypothesis.base_strategy_id
                                  AND qualified_hypothesis.base_strategy_version =
                                        hypothesis.base_strategy_version
                                  AND qualified_hypothesis.base_parameter_hash =
                                        hypothesis.base_parameter_hash
                                  AND qualified_hypothesis.hypothesis->'parameters' =
                                        hypothesis.hypothesis->'parameters'
                                ORDER BY qualified.data_cutoff DESC,
                                         qualified.created_at DESC,
                                         qualified.id DESC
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
                    ORDER BY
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
                      hypothesis.created_at,
                      hypothesis.id
                    LIMIT 1
                    """
                    ),
                    {
                        "evaluator_version": evaluator_version,
                        "data_cutoff": data_cutoff,
                    },
                )
                .mappings()
                .one_or_none()
            )
            if row is None:
                return None
            return self._build_input(
                dict(row),
                bars_by_symbol=bars_by_symbol,
                source_set_hash=source_set_hash,
            )

    def _build_input(
        self,
        row: Mapping[str, Any],
        *,
        bars_by_symbol: Mapping[str, tuple[DailyBar, ...]],
        source_set_hash: str,
    ) -> TrialInput:
        base_parameters = _base_parameters(row)
        hypothesis = row["hypothesis"]
        if not isinstance(hypothesis, dict):
            raise RuntimeError("Stored strategy hypothesis is invalid.")
        proposed = hypothesis.get("parameters")
        if not isinstance(proposed, dict):
            raise RuntimeError("Stored Challenger parameters are invalid.")
        challenger_parameters = TrendPullbackParameters.from_mapping(proposed)
        return TrialInput(
            hypothesis_id=_uuid(row["id"], "hypothesis id"),
            hypothesis_hash=_digest(row["hypothesis_hash"], "hypothesis hash"),
            base_strategy_id=str(row["base_strategy_id"]),
            base_strategy_version=str(row["base_strategy_version"]),
            base_parameter_hash=_digest(row["base_parameter_hash"], "base parameter hash"),
            base_parameters=base_parameters,
            challenger_parameters=challenger_parameters,
            bars_by_symbol=bars_by_symbol,
            source_set_hash=source_set_hash,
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
                    "metrics": _json(trial.metrics_value()),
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
                            "evaluation_trial_hash": trial.trial_hash,
                            "status": trial.status,
                            "promotable": trial.promotable,
                            "reason_codes": list(trial.reason_codes),
                            "data_cutoff": trial.data_cutoff.isoformat(),
                        }
                    ),
                    "occurred_at": occurred_at,
                    "idempotency_key": idempotency_key,
                },
            )
        return True


def run_trial_cycle(
    *,
    settings: Settings,
    repository: TrialRepository,
    now: datetime,
) -> TrialCycleResult:
    if not settings.strategy_trial_enabled:
        return TrialCycleResult("IDLE", ("STRATEGY_TRIAL_DISABLED",))
    try:
        source = repository.next_input(evaluator_version=EVALUATOR_VERSION)
        if source is None:
            return TrialCycleResult("IDLE", ("NO_PENDING_STRATEGY_HYPOTHESIS",))
        trial = evaluate_challenger(
            bars_by_symbol=source.bars_by_symbol,
            base_parameters=source.base_parameters,
            challenger_parameters=source.challenger_parameters,
            source_set_hash=source.source_set_hash,
            base_parameter_hash=source.base_parameter_hash,
        )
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


def run_trial_loop(
    *,
    settings: Settings,
    repository: TrialRepository,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    sleep: Callable[[float], None] = time.sleep,
    emit: Callable[[str], None] = print,
    max_cycles: int | None = None,
) -> None:
    completed = 0
    while max_cycles is None or completed < max_cycles:
        result = run_trial_cycle(
            settings=settings,
            repository=repository,
            now=clock(),
        )
        emit(json.dumps(asdict(result), sort_keys=True))
        completed += 1
        if max_cycles is None or completed < max_cycles:
            sleep(float(settings.strategy_trial_poll_seconds))


def build_trial_runtime(settings: Settings) -> PostgresTrialRepository:
    return PostgresTrialRepository(build_session_factory(settings))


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
                "evaluation_trial_hash": trial.trial_hash,
            }
        ).encode("utf-8")
    ).hexdigest()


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


def _load_replay_bars(
    session: Session,
) -> tuple[dict[str, tuple[DailyBar, ...]], str]:
    symbols = tuple(
        session.execute(
            text(
                """
                SELECT DISTINCT instrument.symbol
                FROM instruments instrument
                LEFT JOIN universe_memberships membership
                  ON instrument.id = membership.instrument_id
                 AND membership.universe = 'CORE'
                 AND membership.review_status = 'ACTIVE'
                 AND membership.effective_through IS NULL
                WHERE membership.id IS NOT NULL
                   OR instrument.symbol IN ('SPY', 'QQQ', 'XLK')
                ORDER BY instrument.symbol
                """
            )
        ).scalars()
    )
    required = {"SPY", "QQQ", "XLK"}
    if not required.issubset(symbols) or len(set(symbols) - required) < 1:
        raise RuntimeError("Replay universe is incomplete.")
    rows = session.execute(
        text(
            """
            SELECT instrument.symbol, bar.session_date, bar.open, bar.high,
                   bar.low, bar.close, bar.volume, bar.raw_content_hash
            FROM daily_bars bar
            JOIN instruments instrument ON instrument.id = bar.instrument_id
            WHERE instrument.symbol = ANY(CAST(:symbols AS text[]))
              AND bar.quality_status = 'VALID'
              AND bar.is_complete = true
            ORDER BY instrument.symbol, bar.session_date
            """
        ),
        {"symbols": list(symbols)},
    ).mappings()
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        grouped[str(row["symbol"])].append(dict(row))
    if set(grouped) != set(symbols):
        raise RuntimeError("Replay bars are missing for one or more Core symbols.")
    raw_common_sessions: set[object] = set.intersection(
        *(set(row["session_date"] for row in grouped[symbol]) for symbol in symbols)
    )
    if not all(isinstance(value, date) for value in raw_common_sessions):
        raise RuntimeError("Stored replay sessions are invalid.")
    common_sessions = {cast(date, value) for value in raw_common_sessions}
    ordered_sessions = tuple(sorted(common_sessions))[-MAXIMUM_REPLAY_SESSIONS:]
    if len(ordered_sessions) < 252:
        raise RuntimeError("Replay requires 252 aligned complete sessions.")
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
    return bars_by_symbol, _hash_json(hash_evidence)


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
