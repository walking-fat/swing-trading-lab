from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from swing_trading_assistant.config import Settings
from swing_trading_assistant.strategy.backtest import (
    ChallengerTrial,
    evaluate_challenger,
)
from swing_trading_assistant.strategy.champion_v1 import DEFAULT_PARAMETERS, DailyBar
from swing_trading_assistant.strategy.trials import (
    EVALUATOR_VERSION,
    MAXIMUM_TRIALS_PER_GOVERNOR_CYCLE,
    MAXIMUM_VALID_TRIALS_PER_GENERATION,
    PaperShadowComparison,
    TrialInput,
    _current_champion_calibration,
    _govern_replay_verdict,
    _governed_metrics,
    _hash_json,
    _next_valid_trial_ordinal,
    _resolve_replay_bar_versions,
    run_trial_batch,
    run_trial_cycle,
)

NOW = datetime(2026, 9, 4, 8, tzinfo=UTC)


def test_replay_bar_resolver_honors_bound_revision_and_uses_latest_elsewhere() -> None:
    sessions = tuple(date(2025, 1, 1) + timedelta(days=index) for index in range(253))
    rows: list[dict[str, object]] = []
    base_hashes: list[str] = []
    for symbol in ("SPY", "TEST"):
        for index, session in enumerate(sessions):
            raw_hash = f"{index + (0 if symbol == 'SPY' else 1_000):064x}"
            if symbol == "TEST":
                base_hashes.append(raw_hash)
            rows.append(
                {
                    "symbol": symbol,
                    "session_date": session,
                    "open": 100,
                    "high": 101,
                    "low": 99,
                    "close": 100,
                    "volume": 1_000,
                    "raw_content_hash": raw_hash,
                    "observed_at": NOW,
                }
            )
    earlier_revision_hash = "a" * 64
    bound_unselected_revision_hash = "b" * 64
    bound_selected_revision_hash = "c" * 64
    for session, raw_hash in (
        (sessions[0], earlier_revision_hash),
        (sessions[-2], bound_unselected_revision_hash),
        (sessions[-1], bound_selected_revision_hash),
    ):
        rows.append(
            {
                "symbol": "TEST",
                "session_date": session,
                "open": 200,
                "high": 201,
                "low": 199,
                "close": 200,
                "volume": 2_000,
                "raw_content_hash": raw_hash,
                "observed_at": NOW + timedelta(minutes=1),
            }
        )
    expected_hashes = list(base_hashes[-252:])
    expected_hashes[-1] = bound_selected_revision_hash

    resolved = _resolve_replay_bar_versions(
        rows,
        symbols=("SPY", "TEST"),
        evaluation_bar_hashes={"TEST": tuple(expected_hashes)},
    )

    with pytest.raises(RuntimeError, match="immutable evaluation lineage"):
        _resolve_replay_bar_versions(
            rows, symbols=("SPY", "TEST"),
            evaluation_bar_hashes={"TEST": tuple(expected_hashes)}, observed_as_of=NOW,
        )

    assert resolved["TEST"][0]["raw_content_hash"] == earlier_revision_hash
    assert resolved["TEST"][-2]["raw_content_hash"] == base_hashes[-2]
    assert resolved["TEST"][-1]["raw_content_hash"] == bound_selected_revision_hash
    assert len({row["session_date"] for row in resolved["TEST"]}) == 253


def _settings(*, enabled: bool = True) -> Settings:
    return Settings.from_env({"STRATEGY_TRIAL_ENABLED": "true" if enabled else "false"})


def _bars() -> tuple[DailyBar, ...]:
    first = date(2025, 9, 4)
    return tuple(
        DailyBar(
            session=first + timedelta(days=index),
            open=Decimal("99.8") + Decimal(index) / Decimal(10),
            high=Decimal("100.6") + Decimal(index) / Decimal(10),
            low=Decimal("99.4") + Decimal(index) / Decimal(10),
            close=Decimal("100") + Decimal(index) / Decimal(10),
            volume=Decimal("1000000"),
        )
        for index in range(252)
    )


def _source() -> TrialInput:
    bars = _bars()
    return TrialInput(
        hypothesis_id=uuid.uuid4(),
        hypothesis_hash="a" * 64,
        base_strategy_id="champion_trend_pullback",
        base_strategy_version="1.1.0",
        base_parameter_hash="b" * 64,
        base_parameters=DEFAULT_PARAMETERS,
        challenger_parameters=DEFAULT_PARAMETERS.from_mapping(
            {**DEFAULT_PARAMETERS.as_json_value(), "pullback_depth_max": "0.12"}
        ),
        bars_by_symbol={"SPY": bars, "QQQ": bars, "XLK": bars, "TEST": bars},
        symbol_buckets={
            "QQQ": "broad_growth_etf",
            "XLK": "technology_etf",
            "TEST": "core_test",
        },
        source_set_hash="c" * 64,
    )


class _Repository:
    def __init__(
        self,
        source: TrialInput | None,
        *,
        created: bool = True,
        failure: Exception | None = None,
    ) -> None:
        self.source = source
        self.created = created
        self.failure = failure
        self.persisted: ChallengerTrial | None = None

    def next_input(self, *, evaluator_version: str) -> TrialInput | None:
        assert evaluator_version
        if self.failure is not None:
            raise self.failure
        return self.source

    def persist(self, *, source: TrialInput, trial: ChallengerTrial, created_at: datetime) -> bool:
        assert source == self.source
        assert created_at == NOW
        self.persisted = trial
        return self.created


class _QueueRepository:
    def __init__(self, sources: list[TrialInput]) -> None:
        self.sources = sources
        self.persisted: list[TrialInput] = []

    def next_input(self, *, evaluator_version: str) -> TrialInput | None:
        assert evaluator_version
        return self.sources[0] if self.sources else None

    def persist(self, *, source: TrialInput, trial: ChallengerTrial, created_at: datetime) -> bool:
        assert created_at == NOW
        assert trial.evaluator_version
        assert source is self.sources.pop(0)
        self.persisted.append(source)
        return True


def test_trial_cycle_replays_and_persists_fail_closed_verdict() -> None:
    repository = _Repository(_source())

    result = run_trial_cycle(settings=_settings(), repository=repository, now=NOW)

    assert result.status == "COMPLETE"
    assert result.trial_created
    assert not result.promotable
    assert result.reason_codes
    assert repository.persisted is not None
    assert repository.persisted.base_parameter_hash == "b" * 64
    assert repository.persisted.evaluator_version == EVALUATOR_VERSION
    assert repository.persisted.status == "INCOMPLETE"
    assert repository.persisted.reason_codes


def test_trial_input_requires_release_buckets_for_tradable_qqq_and_xlk() -> None:
    with pytest.raises(ValueError, match="buckets must exactly cover"):
        replace(_source(), symbol_buckets={"TEST": "core_test"})


def test_v4_repairs_positive_no_loss_profit_factor_and_requires_comparison() -> None:
    source = _source()
    replay = evaluate_challenger(
        bars_by_symbol=source.bars_by_symbol,
        base_parameters=source.base_parameters,
        challenger_parameters=source.challenger_parameters,
        source_set_hash=source.source_set_hash,
        base_parameter_hash=source.base_parameter_hash,
    )
    positive = replace(
        replay.challenger.walk_forward,
        trades=8,
        winning_trades=8,
        losing_trades=0,
        average_r=Decimal("0.5"),
        profit_factor=None,
    )
    qualified_replay = replace(
        replay,
        status="REJECTED",
        promotable=False,
        reason_codes=(
            "WALK_FORWARD_PROFIT_FACTOR_BELOW_MINIMUM",
            "HOLDOUT_PROFIT_FACTOR_BELOW_MINIMUM",
        ),
        challenger=replace(
            replay.challenger,
            walk_forward=positive,
            holdout=positive,
        ),
    )
    verdict = _govern_replay_verdict(source, qualified_replay)

    assert source.evidence_mode == "SIGNAL_STARVATION_REPLAY"
    assert source.current_champion_calibration is None
    assert source.paper_shadow_comparison is None
    assert verdict.evaluator_version == EVALUATOR_VERSION
    assert verdict.status == "QUALIFIED"
    assert verdict.promotable
    assert verdict.reason_codes == ()


def test_early_diagnostic_replay_is_always_non_promotable() -> None:
    source = replace(_source(), evidence_mode="EARLY_DIAGNOSTIC_REPLAY")
    replay = evaluate_challenger(
        bars_by_symbol=source.bars_by_symbol,
        base_parameters=source.base_parameters,
        challenger_parameters=source.challenger_parameters,
        source_set_hash=source.source_set_hash,
        base_parameter_hash=source.base_parameter_hash,
    )
    replay = replace(replay, status="QUALIFIED", promotable=True, reason_codes=())

    verdict = _govern_replay_verdict(source, replay)

    assert verdict.status == "INCOMPLETE"
    assert not verdict.promotable
    assert verdict.reason_codes == ("EARLY_DIAGNOSTIC_REPLAY_NON_PROMOTABLE",)


def test_execution_diagnostic_replay_is_always_non_promotable() -> None:
    source = replace(_source(), evidence_mode="EXECUTION_DIAGNOSTIC_REPLAY")
    replay = evaluate_challenger(
        bars_by_symbol=source.bars_by_symbol,
        base_parameters=source.base_parameters,
        challenger_parameters=source.challenger_parameters,
        source_set_hash=source.source_set_hash,
        base_parameter_hash=source.base_parameter_hash,
    )
    replay = replace(replay, status="QUALIFIED", promotable=True, reason_codes=())

    verdict = _govern_replay_verdict(source, replay)

    assert verdict.status == "INCOMPLETE"
    assert not verdict.promotable
    assert verdict.reason_codes == ("EXECUTION_DIAGNOSTIC_REPLAY_NON_PROMOTABLE",)


def test_elapsed_evidence_requires_current_champion_calibration() -> None:
    source = replace(
        _source(),
        evidence_mode="ELAPSED_EVIDENCE",
        paper_shadow_comparison=PaperShadowComparison(
            paper_closed_trades=1,
            shadow_observations=1,
            paper_average_gross_return=Decimal("0.02"),
            shadow_average_close_return=Decimal("0.01"),
            evidence_hash="d" * 64,
        ),
    )
    replay = evaluate_challenger(
        bars_by_symbol=source.bars_by_symbol,
        base_parameters=source.base_parameters,
        challenger_parameters=source.challenger_parameters,
        source_set_hash=source.source_set_hash,
        base_parameter_hash=source.base_parameter_hash,
    )
    replay = replace(replay, status="QUALIFIED", promotable=True, reason_codes=())

    verdict = _govern_replay_verdict(source, replay)

    assert verdict.status == "INCOMPLETE"
    assert verdict.reason_codes == ("CURRENT_CHAMPION_CALIBRATION_MISSING",)


def test_missing_replay_capability_remains_retryable_incomplete() -> None:
    source = _source()
    replay = evaluate_challenger(
        bars_by_symbol=source.bars_by_symbol,
        base_parameters=source.base_parameters,
        challenger_parameters=source.challenger_parameters,
        source_set_hash=source.source_set_hash,
        base_parameter_hash=source.base_parameter_hash,
    )
    replay = replace(
        replay,
        status="REJECTED",
        promotable=False,
        reason_codes=("REPLAY_BUCKET_CLASSIFICATION_UNAVAILABLE",),
    )

    verdict = _govern_replay_verdict(source, replay)

    assert verdict.status == "INCOMPLETE"
    assert not verdict.promotable
    assert verdict.reason_codes == ("REPLAY_BUCKET_CLASSIFICATION_UNAVAILABLE",)


def test_v4_rejects_nonpositive_observed_paper_shadow_outcome() -> None:
    source = replace(
        _source(),
        paper_shadow_comparison=PaperShadowComparison(
            paper_closed_trades=2,
            shadow_observations=3,
            paper_average_gross_return=Decimal("-0.01"),
            shadow_average_close_return=Decimal("0.01"),
            evidence_hash="d" * 64,
        ),
    )
    replay = evaluate_challenger(
        bars_by_symbol=source.bars_by_symbol,
        base_parameters=source.base_parameters,
        challenger_parameters=source.challenger_parameters,
        source_set_hash=source.source_set_hash,
        base_parameter_hash=source.base_parameter_hash,
    )
    replay = replace(replay, status="QUALIFIED", promotable=True, reason_codes=())

    verdict = _govern_replay_verdict(source, replay)

    assert verdict.status == "REJECTED"
    assert not verdict.promotable
    assert verdict.reason_codes == ("PAPER_OBSERVED_RETURN_NOT_POSITIVE",)


def test_current_champion_calibration_is_bounded_and_not_challenger_evidence() -> None:
    evidence: dict[str, object] = {
        "schema_version": "champion-paper-shadow-calibration-v1",
        "scope": "CURRENT_CHAMPION_PAPER_AND_ACCEPTED_SHADOW",
        "strategy_id": "champion_trend_pullback",
        "strategy_version": "1.1.0",
        "paper_complete_closed_trades": 2,
        "paper_average_gross_return": "0.03",
        "shadow_horizon_sessions": 10,
        "shadow_accepted_observations": 3,
        "shadow_average_close_return": "0.01",
    }
    evidence["evidence_hash"] = _hash_json(evidence)
    comparison = _current_champion_calibration(
        {
            "base_strategy_id": "champion_trend_pullback",
            "base_strategy_version": "1.1.0",
            "source_report": {
                "strategy_trial_evidence": evidence,
            },
        }
    )

    assert comparison is not None
    assert comparison["scope"] == "CURRENT_CHAMPION_PAPER_AND_ACCEPTED_SHADOW"
    assert comparison["complete"] is True
    assert comparison["paper_closed_trades"] == 2
    assert comparison["shadow_observations"] == 3
    assert comparison["paper_average_gross_return"] == "0.03"
    assert comparison["shadow_average_close_return"] == "0.01"
    assert comparison["return_delta"] == "0.02"
    assert comparison["qualifies_challenger"] is False


def test_family_generation_freezes_holdout_identity_across_parameter_trials() -> None:
    first = _source()
    second = replace(
        first,
        hypothesis_id=uuid.uuid4(),
        hypothesis_hash="d" * 64,
        challenger_parameters=DEFAULT_PARAMETERS.from_mapping(
            {**DEFAULT_PARAMETERS.as_json_value(), "pullback_depth_max": "0.15"}
        ),
        valid_trial_ordinal=2,
    )

    assert first.family_generation_id == second.family_generation_id
    assert first.frozen_holdout_id == second.frozen_holdout_id
    assert first.valid_trial_ordinal == 1
    assert second.valid_trial_ordinal == 2

    replay = evaluate_challenger(
        bars_by_symbol=second.bars_by_symbol,
        base_parameters=second.base_parameters,
        challenger_parameters=second.challenger_parameters,
        source_set_hash=second.source_set_hash,
        base_parameter_hash=second.base_parameter_hash,
    )
    governed = _govern_replay_verdict(second, replay)
    governance = _governed_metrics(second, governed)["governance"]
    assert governance["family_generation_id"] == first.family_generation_id
    assert governance["frozen_holdout_id"] == first.frozen_holdout_id
    assert governance["valid_trial_ordinal"] == 2
    assert governance["paper_authority"] is False
    assert governance["live_authority"] is False

    shifted_bars = tuple(replace(bar, session=bar.session + timedelta(days=1)) for bar in _bars())
    next_generation = replace(
        first,
        bars_by_symbol={
            "SPY": shifted_bars,
            "QQQ": shifted_bars,
            "XLK": shifted_bars,
            "TEST": shifted_bars,
        },
        source_set_hash="e" * 64,
        valid_trial_ordinal=1,
    )
    assert next_generation.data_cutoff > first.data_cutoff
    assert next_generation.family_generation_id != first.family_generation_id
    assert next_generation.frozen_holdout_id != first.frozen_holdout_id


def test_frozen_generation_enforces_strict_valid_trial_limit() -> None:
    assert MAXIMUM_VALID_TRIALS_PER_GENERATION == 8
    assert _next_valid_trial_ordinal(7) == 8
    assert _next_valid_trial_ordinal(8) is None
    with pytest.raises(RuntimeError, match="exceeded its trial limit"):
        _next_valid_trial_ordinal(9)
    with pytest.raises(ValueError, match="between 1 and 8"):
        replace(_source(), valid_trial_ordinal=9)


def test_trial_record_identity_binds_identical_replay_to_each_hypothesis() -> None:
    first_source = _source()
    second_source = replace(
        first_source,
        hypothesis_id=uuid.uuid4(),
        hypothesis_hash="d" * 64,
    )

    first = run_trial_cycle(settings=_settings(), repository=_Repository(first_source), now=NOW)
    second = run_trial_cycle(settings=_settings(), repository=_Repository(second_source), now=NOW)

    assert first.trial_hash is not None
    assert second.trial_hash is not None
    assert first.trial_hash != second.trial_hash


def test_trial_cycle_waits_without_pending_hypothesis() -> None:
    repository = _Repository(None)
    result = run_trial_cycle(settings=_settings(), repository=repository, now=NOW)

    assert result.status == "IDLE"
    assert result.reason_codes == ("NO_PENDING_STRATEGY_HYPOTHESIS",)
    assert repository.persisted is None


def test_trial_cycle_is_independently_disabled_and_sanitizes_failures() -> None:
    disabled = _Repository(_source())
    result = run_trial_cycle(settings=_settings(enabled=False), repository=disabled, now=NOW)
    assert result.reason_codes == ("STRATEGY_TRIAL_DISABLED",)
    assert disabled.persisted is None

    failed = run_trial_cycle(
        settings=_settings(),
        repository=_Repository(_source(), failure=RuntimeError("secret-value")),
        now=NOW,
    )
    assert failed.status == "FAILED_CLOSED"
    assert failed.reason_codes == ("STRATEGY_TRIAL_RUNTIMEERROR",)


def test_ps_107_backfill_after_freeze_waits_without_persisting_or_failing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import swing_trading_assistant.strategy.trials as trials

    bars = _bars()
    executed: list[object] = []

    class _Result:
        def scalar_one(self) -> bool:
            return True

    class _Session:
        def __enter__(self) -> _Session:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def execute(self, statement: object, *args: object) -> _Result:
            executed.append(statement)
            return _Result()

    frozen_cutoffs: list[date] = []

    def frozen(session: object, *, evaluator_version: str, data_cutoff: date):  # type: ignore[no-untyped-def]
        frozen_cutoffs.append(data_cutoff)
        return data_cutoff, "d" * 64, "e" * 64, 3

    monkeypatch.setattr(
        trials, "_load_replay_bars",
        lambda session: trials._LoadedReplaySource(
            bars_by_symbol={"SPY": bars, "QQQ": bars},
            symbol_buckets={"QQQ": "broad_growth_etf"},
            source_set_hash="c" * 64,
            strategy_id="champion_trend_pullback",
            strategy_version="1.1.0",
        ),
    )
    monkeypatch.setattr(trials, "_frozen_generation_context", frozen)
    recorded: list[dict[str, object]] = []

    class Repository(trials.PostgresTrialRepository):
        def persist(self, **values: object) -> bool:
            raise AssertionError("a changed frozen generation must persist nothing")

        def record_evaluation_failure(self, **values: object) -> None:
            recorded.append(values)

    repository = Repository(lambda: _Session())  # type: ignore[arg-type]

    result = run_trial_cycle(settings=_settings(), repository=repository, now=NOW)

    assert result.status == "IDLE"
    assert result.reason_codes == ("FROZEN_REPLAY_EVIDENCE_CHANGED",)
    assert not result.trial_created
    assert frozen_cutoffs == [bars[-1].session]
    assert len(executed) == 1  # only the candidate probe; nothing re-evaluated
    assert recorded == []
    # The next cycle with unchanged evidence still waits; nothing is re-frozen.
    again = run_trial_batch(settings=_settings(), repository=repository, now=NOW)
    assert again.status == "IDLE"
    assert again.reason_codes == ("FROZEN_REPLAY_EVIDENCE_CHANGED",)


@pytest.fixture
def trials_log(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch,
) -> pytest.LogCaptureFixture:
    # Migration tests run alembic's fileConfig, which disables existing loggers.
    import swing_trading_assistant.strategy.trials as trials

    monkeypatch.setattr(trials._LOGGER, "disabled", False)
    caplog.set_level("ERROR", logger="swing_trading_assistant.strategy.trials")
    return caplog


def test_ps_107_trial_failure_logs_traceback_and_unrecordable_input_failure(
    trials_log: pytest.LogCaptureFixture,
) -> None:
    result = run_trial_cycle(
        settings=_settings(),
        repository=_Repository(_source(), failure=RuntimeError("secret-value")),
        now=NOW,
    )
    assert result.reason_codes == ("STRATEGY_TRIAL_RUNTIMEERROR",)
    [record] = trials_log.records
    assert "STRATEGY_TRIAL_FAILED_CLOSED" in record.getMessage()
    assert "STRATEGY_TRIAL_RUNTIMEERROR" in record.getMessage()
    assert "could not be recorded" in record.getMessage()
    assert record.exc_info is not None
    assert isinstance(record.exc_info[1], RuntimeError)


def test_ps_107_unwritable_failure_record_logs_both_tracebacks(
    monkeypatch: pytest.MonkeyPatch, trials_log: pytest.LogCaptureFixture,
) -> None:
    import swing_trading_assistant.strategy.trials as trials

    class Repository(_Repository):
        def record_evaluation_failure(self, **kwargs: object) -> None:
            raise OSError("audit offline")

    def fail(**kwargs: object) -> None:
        raise ValueError("unrecoverable data")

    monkeypatch.setattr(trials, "evaluate_challenger", fail)
    result = run_trial_cycle(settings=_settings(), repository=Repository(_source()), now=NOW)

    assert result.reason_codes == (
        "STRATEGY_TRIAL_VALUEERROR", "TRIAL_RECOVERY_AUDIT_UNAVAILABLE",
    )
    first, second = trials_log.records
    assert "STRATEGY_TRIAL_VALUEERROR" in first.getMessage()
    assert first.exc_info is not None and isinstance(first.exc_info[1], ValueError)
    assert "TRIAL_RECOVERY_AUDIT_UNAVAILABLE" in second.getMessage()
    assert second.exc_info is not None and isinstance(second.exc_info[1], OSError)


def test_trial_batch_drains_multiple_pending_hypotheses_without_polling_delay() -> None:
    repository = _QueueRepository([_source(), _source(), _source()])

    result = run_trial_batch(settings=_settings(), repository=repository, now=NOW)

    assert result.status == "COMPLETE"
    assert result.trials_created == 3
    assert result.trial_created
    assert not result.batch_limit_reached
    assert len(repository.persisted) == 3


def test_trial_batch_stops_at_a_hard_bound_and_reports_remaining_work() -> None:
    repository = _QueueRepository([_source() for _ in range(MAXIMUM_TRIALS_PER_GOVERNOR_CYCLE + 1)])

    result = run_trial_batch(settings=_settings(), repository=repository, now=NOW)

    assert result.trials_created == MAXIMUM_TRIALS_PER_GOVERNOR_CYCLE
    assert result.batch_limit_reached
    assert len(repository.sources) == 1


def test_bounded_research_is_never_promotable() -> None:
    source = replace(_source(), evidence_mode="BOUNDED_RESEARCH_REPLAY")
    replay = evaluate_challenger(
        bars_by_symbol=source.bars_by_symbol,
        base_parameters=source.base_parameters,
        challenger_parameters=source.challenger_parameters,
        source_set_hash=source.source_set_hash,
        base_parameter_hash=source.base_parameter_hash,
    )
    replay = replace(replay, status="QUALIFIED", promotable=True, reason_codes=())
    governed = _govern_replay_verdict(source, replay)
    assert governed.status == "INCOMPLETE"
    assert governed.promotable is False
    assert governed.reason_codes == ("BOUNDED_RESEARCH_REPLAY_NON_PROMOTABLE",)
    window = _governed_metrics(source, governed)["data_window"]
    assert window["aligned_bar_sessions"] == len(source.bars_by_symbol["SPY"])
    assert window["effective_signal_sessions"] == replay.challenger.all_periods.signal_sessions
    assert window["pre_signal_bar_sessions"] + window["effective_signal_sessions"] + window[
        "forward_outcome_bar_sessions"
    ] == window["aligned_bar_sessions"]
    assert window["point_in_time_membership_proven"] is False
    windows = window["windows"]
    assert windows["development"]["last_signal_session"] < windows["walk_forward"][
        "first_signal_session"
    ]
    assert windows["walk_forward"]["last_signal_session"] < windows["holdout"][
        "first_signal_session"
    ]


def test_replay_does_not_use_future_corrections() -> None:
    original = {
        "symbol": "SPY", "session_date": date(2026, 9, 1),
        "raw_content_hash": "a" * 64, "observed_at": NOW,
    }
    future = {**original, "raw_content_hash": "b" * 64,
              "observed_at": NOW + timedelta(seconds=1)}
    resolved = _resolve_replay_bar_versions(
        [original, future], symbols=("SPY",), evaluation_bar_hashes={}, observed_as_of=NOW
    )
    assert resolved["SPY"] == [original]
    with pytest.raises(RuntimeError, match="missing"):
        _resolve_replay_bar_versions(
            [future], symbols=("SPY",), evaluation_bar_hashes={}, observed_as_of=NOW
        )


def test_evaluation_failure_is_sanitized_and_audited(monkeypatch: pytest.MonkeyPatch) -> None:
    import swing_trading_assistant.strategy.trials as trials

    recorded: list[dict[str, object]] = []

    class Repository(_Repository):
        def record_evaluation_failure(self, **kwargs: object) -> None:
            recorded.append(kwargs)

    def fail(**kwargs: object) -> None:
        raise ValueError("secret unrecoverable data")

    monkeypatch.setattr(trials, "evaluate_challenger", fail)
    result = run_trial_cycle(settings=_settings(), repository=Repository(_source()), now=NOW)
    assert result.status == "FAILED_CLOSED"
    assert recorded[0]["reason_code"] == "STRATEGY_TRIAL_VALUEERROR"
    assert "secret" not in str(recorded)


def test_persistence_failure_does_not_consume_evaluation_budget() -> None:
    recorded: list[dict[str, object]] = []

    class Repository(_Repository):
        def record_evaluation_failure(self, **kwargs: object) -> None:
            recorded.append(kwargs)

    result = run_trial_cycle(
        settings=_settings(), repository=Repository(_source(), failure=RuntimeError("offline")),
        now=NOW,
    )
    assert result.status == "FAILED_CLOSED"
    assert recorded == []


def test_postgres_evaluation_failure_budget_is_durable_and_recovers() -> None:
    import os

    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import Session, sessionmaker

    from swing_trading_assistant.strategy.trials import PostgresTrialRepository

    if os.environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("requires disposable migrated PostgreSQL")
    engine = create_engine(os.environ["DATABASE_URL"])
    with engine.connect() as connection:
        transaction = connection.begin()
        try:
            factory = sessionmaker(
                bind=connection, class_=Session, expire_on_commit=False,
                join_transaction_mode="create_savepoint",
            )
            repository = PostgresTrialRepository(factory)
            source = _source()
            for _ in range(5):
                repository.record_evaluation_failure(
                    source=source, reason_code="STRATEGY_TRIAL_VALUEERROR", occurred_at=NOW
                )
            events = list(connection.execute(text("""
                SELECT event_data FROM audit_events
                WHERE entity_id = :id AND action = 'STRATEGY_TRIAL_EVALUATION_FAILED'
                ORDER BY event_data->>'attempt'
            """), {"id": source.hypothesis_id}).scalars())
            assert [event["attempt"] for event in events] == [1, 2, 3]
            assert events[-1]["next_condition"] == "NEW_REPLAY_SOURCE_OR_EVALUATOR_VERSION"
            assert events[-1]["paper_authority"] is False
            repository.record_evaluation_failure(
                source=replace(source, source_set_hash="f" * 64),
                reason_code="STRATEGY_TRIAL_VALUEERROR", occurred_at=NOW,
            )
            assert connection.execute(text("""
                SELECT count(*) FROM audit_events
                WHERE entity_id = :id AND action = 'STRATEGY_TRIAL_EVALUATION_FAILED'
            """), {"id": source.hypothesis_id}).scalar_one() == 4
        finally:
            transaction.rollback()
    engine.dispose()
