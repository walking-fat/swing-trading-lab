"""W-01g research disposition ledger on real PostgreSQL (disposable database only).

Every test runs inside one outer transaction that is rolled back, except the
migration round trip, which creates and drops its own throwaway database.
"""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from scripts import record_disposition
from swing_trading_assistant.persistence.research_dispositions import (
    SHADOW_PENDING_REASON,
    PostgresResearchDispositionRepository,
    collect_disposition_summary,
    weekly_experiment_proposal_id,
)
from swing_trading_assistant.readiness import ALEMBIC_HEAD

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1", reason="requires isolated PostgreSQL"
)

PREVIOUS = "0041_exit_stop_replace"
T0 = datetime(2052, 1, 5, 16, tzinfo=UTC)


@pytest.fixture
def rolled_back() -> Iterator[tuple[Any, sessionmaker[Session]]]:
    engine = create_engine(os.environ["DATABASE_URL"])
    connection = engine.connect()
    outer = connection.begin()
    factory = sessionmaker(bind=connection, class_=Session, expire_on_commit=False,
                           join_transaction_mode="create_savepoint")
    try:
        yield connection, factory
    finally:
        outer.rollback()
        connection.close()
        engine.dispose()


def _repository(factory: sessionmaker[Session], now: datetime = T0) -> Any:
    return PostgresResearchDispositionRepository(factory, clock=lambda: now)


def _append(repository: Any, proposal_id: str, **overrides: Any) -> bool:
    values: dict[str, Any] = {
        "proposal_id": proposal_id, "proposal_source": "MANUAL",
        "proposed_at": T0 - timedelta(days=1), "disposition": "DEFERRED",
        "reason": "awaiting model review", "reviewer": "coordinator",
        "idempotency_key": f"test:{proposal_id}:DEFERRED",
    }
    return bool(repository.append(**{**values, **overrides}))


def test_migration_round_trip_on_a_throwaway_database(monkeypatch: pytest.MonkeyPatch) -> None:
    shared = make_url(os.environ["DATABASE_URL"])
    name = "swing_w01g_" + uuid.uuid4().hex
    admin = create_engine(shared, isolation_level="AUTOCOMMIT")
    with admin.connect() as connection:
        connection.exec_driver_sql(f'CREATE DATABASE "{name}"')
    url = shared.set(database=name)
    monkeypatch.setenv("DATABASE_URL", url.render_as_string(hide_password=False))
    engine = create_engine(url, isolation_level="AUTOCOMMIT")
    config = Config("alembic.ini")

    def state() -> tuple[str, bool]:
        with engine.connect() as connection:
            version = connection.execute(text("SELECT version_num FROM alembic_version"))\
                .scalar_one()
            present = connection.execute(text(
                "SELECT to_regclass('research_dispositions') IS NOT NULL")).scalar_one()
        return str(version), bool(present)

    try:
        command.upgrade(config, "head")
        assert state() == (ALEMBIC_HEAD, True)
        command.downgrade(config, PREVIOUS)
        assert state() == (PREVIOUS, False)
        command.upgrade(config, "head")
        assert state() == (ALEMBIC_HEAD, True)
        with engine.connect() as connection:
            triggers = set(connection.execute(text(
                "SELECT tgname FROM pg_trigger WHERE tgrelid = 'research_dispositions'::regclass "
                "AND NOT tgisinternal")).scalars())
            assert triggers == {"research_dispositions_append_only",
                                "research_dispositions_no_truncate"}
            connection.execute(text(
                "INSERT INTO research_dispositions (id, proposal_id, proposal_source, "
                "proposed_at, disposition, reason, reviewer, recorded_at, idempotency_key) "
                "VALUES (:id, 'p', 'MANUAL', :at, 'DEFERRED', 'r', 'owner', :at, 'k')"),
                {"id": uuid.uuid4(), "at": T0})
        # A recorded ledger is never discarded by a schema rollback.
        with pytest.raises(DBAPIError, match="0042 downgrade refused"):
            command.downgrade(config, PREVIOUS)
        # Later empty revisions may step down first; 0042 itself stays applied.
        assert state() == ("0042_research_dispositions", True)
    finally:
        engine.dispose()
        with admin.connect() as connection:
            connection.exec_driver_sql(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        admin.dispose()


def test_append_refuses_duplicates_and_rejects_update_delete_truncate(rolled_back) -> None:
    connection, factory = rolled_back
    repository = _repository(factory)
    proposal = f"manual-{uuid.uuid4()}"
    assert _append(repository, proposal)
    # The retried identical event (same key) is refused, even with other text.
    assert not _append(repository, proposal, reason="different words")
    assert connection.execute(text(
        "SELECT count(*) FROM research_dispositions WHERE proposal_id = :p"),
        {"p": proposal}).scalar_one() == 1
    for statement in (
        "UPDATE research_dispositions SET reason = 'edited' WHERE proposal_id = :p",
        "DELETE FROM research_dispositions WHERE proposal_id = :p",
        "TRUNCATE research_dispositions",
    ):
        savepoint = connection.begin_nested()
        with pytest.raises(DBAPIError, match="append-only"):
            connection.execute(text(statement), {"p": proposal})
        savepoint.rollback()
    valid = {"source": "MANUAL", "disposition": "DEFERRED", "reason": "r"}
    for column, value in (("disposition", "ACCEPTED"), ("source", "AI"), ("reason", " ")):
        savepoint = connection.begin_nested()
        with pytest.raises(DBAPIError):
            connection.execute(text(
                "INSERT INTO research_dispositions (id, proposal_id, proposal_source, "
                "proposed_at, disposition, reason, reviewer, recorded_at, idempotency_key) "
                "VALUES (:id, :p, :source, :at, :disposition, :reason, 'owner', :at, :k)"),
                {**valid, column: value, "id": uuid.uuid4(), "p": proposal, "at": T0,
                 "k": str(uuid.uuid4())})
        savepoint.rollback()


def test_deferred_then_registered_latest_wins(rolled_back) -> None:
    _, factory = rolled_back
    repository = _repository(factory)
    proposal = f"manual-{uuid.uuid4()}"
    other = f"manual-{uuid.uuid4()}"
    assert _append(repository, proposal, recorded_at=T0)
    assert _append(repository, proposal, disposition="REGISTERED", reason="Pre-registered.",
                   reviewer="gpt61sol", evidence_ref="docs/reviews/x.md",
                   idempotency_key=f"test:{proposal}:REGISTERED",
                   recorded_at=T0 + timedelta(days=2))
    assert _append(repository, other, recorded_at=T0)
    latest = repository.latest_disposition_by_proposal([proposal, other, "absent"])
    assert set(latest) == {proposal, other}
    assert latest[proposal].disposition == "REGISTERED"
    assert latest[proposal].reviewer == "gpt61sol"
    assert latest[proposal].proposed_at == T0 - timedelta(days=1)
    assert latest[other].disposition == "DEFERRED"
    assert [row.disposition for row in repository.history(proposal)] == [
        "DEFERRED", "REGISTERED"]
    assert repository.latest_disposition_by_proposal([]) == {}
    everything = repository.latest_disposition_by_proposal(proposal_source="MANUAL")
    assert everything[proposal].disposition == "REGISTERED"


def _seed_hypothesis(connection: Any, created_at: datetime) -> uuid.UUID:
    report_id, hypothesis_id = uuid.uuid4(), uuid.uuid4()
    connection.execute(text(
        "INSERT INTO advisor_reports (id, signal_session, as_of, strategy_id, "
        "strategy_version, model, reasoning_effort, prompt_version, source_set_hash, "
        "report_hash, response_id, report, input_tokens, output_tokens, created_at) "
        "VALUES (:id, :session, :at, :sid, '1.0.0', 'stub', 'medium', 'w01g-test', :sset, "
        ":rhash, :resp, '{}'::jsonb, 1, 1, :at)"),
        {"id": report_id, "session": created_at.date(), "at": created_at,
         "sid": f"w01g_{report_id.hex[:12]}", "sset": "b" * 64,
         "rhash": hashlib.sha256(report_id.bytes).hexdigest(),
         "resp": f"w01g-report-{report_id}"})
    connection.execute(text(
        "INSERT INTO strategy_hypotheses (id, source_report_id, schema_version, family, "
        "base_strategy_id, base_strategy_version, base_parameter_hash, model, "
        "reasoning_effort, prompt_version, source_set_hash, hypothesis_hash, response_id, "
        "hypothesis, input_tokens, output_tokens, complete, executable, created_at) "
        "VALUES (:id, :report, '1.0', 'trend_pullback_v1', 'champion_trend_pullback', "
        "'1.1.0', :bhash, 'stub', 'medium', 'w01g-test', :sset, :hhash, :resp, "
        "'{}'::jsonb, 1, 1, true, false, :at)"),
        {"id": hypothesis_id, "report": report_id, "bhash": "b" * 64, "sset": "c" * 64,
         "hhash": hashlib.sha256(hypothesis_id.bytes).hexdigest(),
         "resp": f"w01g-hypothesis-{hypothesis_id}", "at": created_at})
    return hypothesis_id


def test_trial_verdicts_append_rejected_or_deferred_dispositions(rolled_back) -> None:
    from test_strategy_trials import _source

    from swing_trading_assistant.strategy.backtest import evaluate_challenger
    from swing_trading_assistant.strategy.trials import (
        PostgresTrialRepository,
        _govern_replay_verdict,
    )

    connection, factory = rolled_back
    trials = PostgresTrialRepository(factory)
    rejected_id = _seed_hypothesis(connection, T0 - timedelta(days=3))
    qualified_id = _seed_hypothesis(connection, T0 - timedelta(days=2))
    source = replace(_source(), hypothesis_id=rejected_id)
    replay = evaluate_challenger(
        bars_by_symbol=source.bars_by_symbol, symbol_buckets=source.symbol_buckets,
        base_parameters=source.base_parameters,
        challenger_parameters=source.challenger_parameters,
        source_set_hash=source.source_set_hash, base_parameter_hash=source.base_parameter_hash,
    )
    verdict = _govern_replay_verdict(source, replay)
    assert verdict.status == "INCOMPLETE" and not verdict.promotable
    assert trials.persist(source=source, trial=verdict, created_at=T0)
    assert not trials.persist(source=source, trial=verdict, created_at=T0)  # retried event
    qualified_source = replace(source, hypothesis_id=qualified_id,
                               hypothesis_hash=hashlib.sha256(qualified_id.bytes).hexdigest())
    qualified = replace(verdict, status="QUALIFIED", promotable=True, reason_codes=())
    assert trials.persist(source=qualified_source, trial=qualified, created_at=T0)

    latest = _repository(factory).latest_disposition_by_proposal(
        [str(rejected_id), str(qualified_id)], proposal_source="HYPOTHESIS")
    rejected = latest[str(rejected_id)]
    assert rejected.disposition == "REJECTED"
    assert rejected.reason == "trial INCOMPLETE: " + ",".join(sorted(verdict.reason_codes))
    assert rejected.proposed_at == T0 - timedelta(days=3)
    assert rejected.recorded_at == T0
    assert rejected.reviewer == "system:deterministic-governor"
    assert rejected.strategy_hash == source.challenger_parameters.parameter_hash
    assert rejected.data_hash == source.source_set_hash
    trial_id = connection.execute(text(
        "SELECT id FROM strategy_trials WHERE hypothesis_id = :id"), {"id": rejected_id}
    ).scalar_one()
    assert rejected.evidence_ref == f"strategy_trials:{trial_id}"
    assert latest[str(qualified_id)].disposition == "DEFERRED"
    assert latest[str(qualified_id)].reason == SHADOW_PENDING_REASON
    assert connection.execute(text(
        "SELECT count(*) FROM research_dispositions WHERE proposal_id = :p"),
        {"p": str(rejected_id)}).scalar_one() == 1


def test_weekly_critique_report_appends_one_deferred_disposition(rolled_back) -> None:
    from test_weekly_advisor import Budget, _client, _critique, _weekly_source

    from swing_trading_assistant.advisor import (
        PROMPT_VERSION,
        PostgresAdvisorRepository,
        _hash_json,
    )

    def scoped(source: Any, **changes: Any) -> Any:
        # The persisted calibration summary must name the report's own scope.
        source = replace(source, **changes)
        shadow = {key: value for key, value in source.facts["shadow_outcome_summary"].items()
                  if key != "content_hash"}
        shadow["scope"] = {**shadow["scope"], "strategy_id": source.strategy_id,
                           "current_signal_session": source.signal_session.isoformat()}
        shadow["content_hash"] = _hash_json(shadow)
        facts = {**source.facts, "shadow_outcome_summary": shadow}
        return replace(source, facts=facts, source_set_hash=_hash_json(facts))

    connection, factory = rolled_back
    client = _client(Budget(), [])
    try:
        source = scoped(_weekly_source(), strategy_id=f"w01g_{uuid.uuid4().hex[:12]}")
        report = client.analyze(source)
    finally:
        client.close()
    advisor = PostgresAdvisorRepository(factory)
    assert advisor.persist(source=source, report=report, reasoning_effort="medium",
                           prompt_version=PROMPT_VERSION, created_at=T0)
    proposal_id = weekly_experiment_proposal_id(_critique()["next_experiment"])
    rows = connection.execute(text(
        "SELECT * FROM research_dispositions WHERE proposal_id = :p"), {"p": proposal_id}
    ).mappings().all()
    assert len(rows) == 1
    row = rows[0]
    assert (row["proposal_source"], row["disposition"], row["reason"]) == (
        "WEEKLY_CRITIQUE", "DEFERRED", "awaiting model review")
    report_id = connection.execute(text(
        "SELECT id FROM advisor_reports WHERE strategy_id = :s"), {"s": source.strategy_id}
    ).scalar_one()
    assert row["evidence_ref"] == f"advisor_reports:{report_id}"
    assert row["proposed_at"] == row["recorded_at"] == T0
    # The mail text is unchanged: the experiment still renders as before.
    stored = connection.execute(text(
        "SELECT report->'weekly_critique'->'next_experiment' FROM advisor_reports "
        "WHERE id = :id"), {"id": report_id}).scalar_one()
    assert stored == _critique()["next_experiment"]
    # The same experiment proposed again next week is not a second DEFERRED row.
    later = scoped(source, signal_session=source.signal_session + timedelta(days=7),
                   strategy_id=f"w01g_{uuid.uuid4().hex[:12]}")
    assert advisor.persist(source=later, report=replace(report, response_id="response_next"),
                           reasoning_effort="medium",
                           prompt_version=PROMPT_VERSION, created_at=T0 + timedelta(days=7))
    assert connection.execute(text(
        "SELECT count(*) FROM research_dispositions WHERE proposal_id = :p"),
        {"p": proposal_id}).scalar_one() == 1


def test_open_proposals_lists_undisposed_hypotheses_past_seven_days(rolled_back) -> None:
    connection, factory = rolled_back
    now = T0 + timedelta(days=30)
    overdue = _seed_hypothesis(connection, now - timedelta(days=7, minutes=1))
    edge = _seed_hypothesis(connection, now - timedelta(days=7))  # due, not yet past
    fresh = _seed_hypothesis(connection, now - timedelta(days=2))
    disposed = _seed_hypothesis(connection, now - timedelta(days=20))
    repository = _repository(factory, now)
    assert _append(repository, str(disposed), proposal_source="HYPOTHESIS",
                   proposed_at=now - timedelta(days=20), disposition="REJECTED",
                   reason="duplicate", recorded_at=now - timedelta(days=19))
    found = {item.proposal_id: item for item in repository.open_proposals(7)}
    assert str(overdue) in found
    assert found[str(overdue)].age_days == 7
    assert found[str(overdue)].proposal_source == "HYPOTHESIS"
    assert {str(edge), str(fresh), str(disposed)}.isdisjoint(found)
    assert str(fresh) in {item.proposal_id for item in repository.open_proposals(1)}
    # Scorecard block through the same read-only SQL.

    def run(sql: str, params: Any) -> list[dict[str, Any]]:
        return [dict(row) for row in connection.execute(text(sql), dict(params)).mappings()]

    summary = collect_disposition_summary(
        run, as_of=now, month_start=now - timedelta(days=25), month_end=now,
        month="2052-02")
    assert summary is not None
    assert summary.counts["REJECTED"] >= 1
    assert str(overdue) in {item.proposal_id for item in summary.past_due}
    assert str(disposed) not in {item.proposal_id for item in summary.past_due}


def test_cli_round_trip_against_the_ledger(rolled_back, capsys) -> None:
    connection, factory = rolled_back
    repository = _repository(factory)
    hypothesis_id = _seed_hypothesis(connection, T0 - timedelta(days=9))
    args = ["--proposal-id", str(hypothesis_id), "--source", "HYPOTHESIS",
            "--disposition", "REJECTED", "--reason", "Same parameters as a rejected variant.",
            "--reviewer", "gpt61sol", "--evidence-ref", "N-05"]
    assert record_disposition.run(["--list-open"], repository) == 0
    assert str(hypothesis_id) in capsys.readouterr().out
    assert record_disposition.run(args, repository) == 0
    assert record_disposition.run(args, repository) == 1
    capsys.readouterr()
    assert record_disposition.run(["--show", str(hypothesis_id)], repository) == 0
    shown = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert len(shown) == 1
    assert shown[0]["disposition"] == "REJECTED"
    assert shown[0]["reviewer"] == "gpt61sol"
    assert shown[0]["evidence_ref"] == "N-05"
    assert shown[0]["proposed_at"] == (T0 - timedelta(days=9)).isoformat()
    assert record_disposition.run(["--list-open"], repository) == 0
    assert str(hypothesis_id) not in capsys.readouterr().out


def test_activation_mail_counts_registered_experiments_since_last_promotion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from test_learning_loop_e2e_postgres import T0 as E2E_T0
    from test_learning_loop_e2e_postgres import _promote

    from swing_trading_assistant.notifier import PostgresNotificationRepository

    engine = create_engine(os.environ["DATABASE_URL"], pool_pre_ping=True)
    connection = engine.connect()
    outer = connection.begin()
    factory = sessionmaker(bind=connection, class_=Session, expire_on_commit=False,
                           join_transaction_mode="create_savepoint")
    try:
        repository = _repository(factory, E2E_T0)
        at = E2E_T0 + timedelta(minutes=2)
        # Counted: a REGISTERED weekly experiment and a REGISTERED manual one.
        for source in ("WEEKLY_CRITIQUE", "MANUAL"):
            assert _append(repository, f"{source}-{uuid.uuid4()}", proposal_source=source,
                           disposition="REGISTERED", reason="registered",
                           idempotency_key=f"test:{uuid.uuid4()}", recorded_at=at,
                           proposed_at=E2E_T0 - timedelta(days=1))
        # Not counted: hypotheses are counted by their trials; DEFERRED is not tried.
        assert _append(repository, str(uuid.uuid4()), proposal_source="HYPOTHESIS",
                       disposition="REGISTERED", reason="registered",
                       idempotency_key=f"test:{uuid.uuid4()}", recorded_at=at,
                       proposed_at=E2E_T0 - timedelta(days=1))
        assert _append(repository, f"w-{uuid.uuid4()}", proposal_source="WEEKLY_CRITIQUE",
                       idempotency_key=f"test:{uuid.uuid4()}", recorded_at=at,
                       proposed_at=E2E_T0 - timedelta(days=1))
        _, _, _, promoted_at = _promote(connection, factory, monkeypatch)
        notifications = PostgresNotificationRepository(factory)
        assert notifications.enqueue_strategy_activation_events(
            recipient_hash="0" * 64, not_before=promoted_at,
            now=promoted_at + timedelta(minutes=1)) == 1
        body = connection.execute(text(
            "SELECT body FROM notification_outbox WHERE source_type='PAPER_STRATEGY_ACTIVATION'"
        )).scalar_one()
        # This transaction has no earlier promotion, so the window is open-ended
        # and also holds trials other integration tests committed to the shared
        # database (e.g. test_postgres_runtime_integration). Count the trials in
        # that same window; this test's own trial is one of them.
        trials = connection.execute(text(
            "SELECT count(*) FROM strategy_trials WHERE created_at <= :at "
            "AND created_at > COALESCE((SELECT max(occurred_at) "
            "FROM paper_strategy_activation_events WHERE action IN "
            "('PROMOTED', 'EXPERIMENTAL') AND occurred_at < :at), '-infinity'::timestamptz)"),
            {"at": promoted_at}).scalar_one()
        assert trials >= 1
        # The trials plus exactly the 2 registered weekly/manual experiments
        # (the HYPOTHESIS and DEFERRED rows add nothing).
        tried = trials + 2
        assert (f"variants tried since last promotion: {tried} "
                f"(Bonferroni 0.05/{tried} = {Decimal('0.05') / tried:.4f})") in body
    finally:
        outer.rollback()
        connection.close()
        engine.dispose()


def test_scorecard_mail_is_stored_after_a_failed_read_it_degrades_on(
    rolled_back, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ledger block degrades to None on a read error; that failed read must
    not abort the transaction that stores the scorecard mail."""
    from swing_trading_assistant import notifier as notifier_module
    from swing_trading_assistant.notifier import PostgresNotificationRepository
    from swing_trading_assistant.scorecard import ScorecardFacts, slot_for_send_month

    connection, factory = rolled_back
    slot = slot_for_send_month(2052, 3)
    attempted: list[bool] = []

    def collect(run: Any, *, month_end: datetime, generated_at: datetime,
                cost_inputs: Any = None, dividend_source: Any = None) -> ScorecardFacts:
        with pytest.raises(DBAPIError):
            run("SELECT * FROM w01g_no_such_ledger", {})
        attempted.append(True)
        assert run("SELECT 1 AS one", {}) == [{"one": 1}]
        return ScorecardFacts(month_end, (), flags=("NO_SESSIONS",))

    monkeypatch.setattr(notifier_module, "collect_scorecard_facts", collect)
    notifications = PostgresNotificationRepository(factory)
    assert notifications.enqueue_monthly_scorecard(
        recipient_hash="0" * 64, not_before=slot.scheduled_at - timedelta(days=1),
        now=slot.scheduled_at) == 1
    assert attempted == [True]
    assert connection.execute(text(
        "SELECT count(*) FROM notification_outbox WHERE dedupe_key = :key"),
        {"key": slot.dedupe_key}).scalar_one() == 1
