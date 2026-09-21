"""Durable bounded collection, first-known cutoffs, and noncausal report context."""

import hashlib
import os
from datetime import UTC, date, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import sessionmaker

from swing_trading_assistant.event_context_repository import (
    EventContextPlanner,
    PostgresEventContextRepository,
    _json,
    _price_path,
    collect_event_context,
)

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
    reason="requires isolated migrated PostgreSQL",
)


@pytest.fixture
def factory():
    engine = create_engine(os.environ["DATABASE_URL"])
    assert engine.url.database.startswith("swing_ui_positions_")
    try:
        yield sessionmaker(bind=engine)
    finally:
        engine.dispose()


def _event(at):
    value = {
        "provider": "FED",
        "source_url": "https://www.federalreserve.gov/test",
        "title": "Official release",
        "summary": "Published information, not advice.",
        "published_at": (at - timedelta(hours=1)).isoformat(),
        "kind": "CONFIRMED_RELEASE",
        "symbols": [],
    }
    value["source_id"] = hashlib.sha256(_json(value).encode()).hexdigest()
    return {**value, "first_observed_at": at.isoformat(), "retrieved_at": at.isoformat()}


def _payload(at, *, event=None, status="AVAILABLE", provider="FED"):
    return {
        "collected_at": at.isoformat(),
        "events": [_event(at) if event is None else event],
        "coverage": [
            {
                "provider": provider,
                "scope": "MACRO",
                "status": status,
                "reason": "OK",
                "retrieved_at": at.isoformat(),
                "request_count": 1,
            }
        ],
        "provider_requests": 1,
    }


def _read(session, version, day, signal, context):
    return collect_event_context(
        session,
        signal_session=day,
        signal_asof=signal,
        context_asof=context,
        strategy_id="test",
        strategy_version=version,
    )


def test_reservation_crash_does_not_repeat_calls_or_claim_zero(factory):
    repository = PostgresEventContextRepository(factory)
    version = str(uuid4())
    now = datetime.now(UTC)
    reservation = repository.reserve(
        signal_session=now.date(), strategy_id="test", strategy_version=version, now=now
    )
    assert reservation is not None and reservation[1] == ()
    assert (
        repository.reserve(
            signal_session=now.date(), strategy_id="test", strategy_version=version, now=now
        )
        is None
    )
    with factory() as session:
        report = _read(session, version, now.date(), now, datetime.now(UTC))
        assert report["status"] == "UNKNOWN" and report["provider_requests"] is None
        assert "CAPTURE_IN_PROGRESS_OR_INTERRUPTED" in str(report["limitations"])


def test_receipt_asof_first_seen_stale_and_immutable(factory):
    repository = PostgresEventContextRepository(factory)
    version = str(uuid4())
    reserved = datetime.now(UTC) - timedelta(minutes=2)
    received = reserved + timedelta(minutes=1)
    identity, _ = repository.reserve(
        signal_session=reserved.date(), strategy_id="test", strategy_version=version, now=reserved
    )
    payload = _payload(received)
    before_receipt = datetime.now(UTC)
    repository.complete(attempt_id=identity, payload=payload)
    repository.complete(attempt_id=identity, payload=payload)
    with factory() as session:
        assert not _read(session, version, reserved.date(), reserved, before_receipt)["events"]
        current = _read(session, version, reserved.date(), reserved, datetime.now(UTC))
        assert current["events"][0]["first_observed_at"] == received.isoformat()
        assert current["events"][0]["known_at_signal"] is False
        assert current["status"] == "AVAILABLE"
        stale = _read(
            session, version, reserved.date(), reserved, datetime.now(UTC) + timedelta(days=2)
        )
        assert stale["status"] == "STALE" and stale["events"][0]["freshness"] == "STALE"
    with pytest.raises(ValueError, match="immutable"):
        repository.complete(attempt_id=identity, payload={**payload, "provider_requests": 2})
    with pytest.raises(DBAPIError), factory.begin() as session:
        session.execute(text("DELETE FROM event_context_attempts WHERE id=:id"), {"id": identity})


def test_unchanged_content_preserves_earliest_known_time(factory):
    repository = PostgresEventContextRepository(factory)
    now = datetime.now(UTC) - timedelta(hours=1)
    original = _event(now)
    for offset in (1, 0):
        observed = now + timedelta(minutes=offset)
        version = str(uuid4())
        identity, _ = repository.reserve(
            signal_session=now.date(),
            strategy_id="test",
            strategy_version=version,
            now=observed - timedelta(seconds=1),
        )
        event = {
            **original,
            "retrieved_at": observed.isoformat(),
            "first_observed_at": observed.isoformat(),
        }
        repository.complete(attempt_id=identity, payload=_payload(observed, event=event))
        with factory() as session:
            report = _read(session, version, now.date(), now, datetime.now(UTC))
            assert (
                report["events"][0]["first_observed_at"]
                == (now + timedelta(minutes=offset)).isoformat()
            )


def test_unauthorized_massive_stays_disabled_on_later_session(factory):
    repository = PostgresEventContextRepository(factory)
    now = datetime.now(UTC)
    version = str(uuid4())
    identity, _ = repository.reserve(
        signal_session=now.date(), strategy_id="test", strategy_version=version, now=now
    )
    repository.complete(
        attempt_id=identity, payload=_payload(now, status="UNAUTHORIZED", provider="MASSIVE")
    )
    assert PostgresEventContextRepository(factory).massive_disabled()


def test_optional_exception_completes_unknown_request_count_without_repeat(factory):
    class Broken:
        calls = 0

        def collect(self, **kwargs):
            self.calls += 1
            raise RuntimeError("secret provider details")

    client = Broken()
    version = str(uuid4())
    planner = EventContextPlanner(PostgresEventContextRepository(factory), client)
    now = datetime.now(UTC)
    for _ in range(2):
        planner.collect(signal_session=now.date(), strategy_id="test", strategy_version=version)
    assert client.calls == 1
    with factory() as session:
        report = _read(session, version, now.date(), now, datetime.now(UTC))
        assert report["status"] == "UNAVAILABLE"
        assert report["provider_requests"] is None and "secret" not in str(report)


def test_price_path_has_fixed_adjustment_basis_and_no_future_revision(factory):
    now = datetime.now(UTC)
    anchor = now - timedelta(days=8)
    instrument = uuid4()
    with factory.begin() as session:
        session.execute(text("CREATE TEMP TABLE instruments(id uuid,symbol text) ON COMMIT DROP"))
        session.execute(
            text(
                "CREATE TEMP TABLE market_sessions(session_date date,open_at timestamptz,"
                "close_at timestamptz,ingested_at timestamptz) ON COMMIT DROP"
            )
        )
        session.execute(
            text(
                "CREATE TEMP TABLE daily_bars(instrument_id uuid,session_date date,"
                "provider text,adjustment_basis text,open numeric,close numeric,"
                "high numeric,low numeric,ingested_at timestamptz,raw_content_hash text,"
                "quality_status text,is_complete bool) "
                "ON COMMIT DROP"
            )
        )
        session.execute(
            text(
                "CREATE TEMP TABLE daily_bar_revisions(instrument_id uuid,"
                "session_date date,provider text,adjustment_basis text,open numeric,close numeric,"
                "high numeric,low numeric,observed_at timestamptz,raw_content_hash text) "
                "ON COMMIT DROP"
            )
        )
        session.execute(text("INSERT INTO instruments VALUES (:id,'XYZ')"), {"id": instrument})
        for day in range(1, 6):
            opened = anchor + timedelta(days=day)
            closed = opened + timedelta(hours=6)
            session.execute(
                text("INSERT INTO market_sessions VALUES (:day,:open,:close,:known)"),
                {"day": opened.date(), "open": opened, "close": closed, "known": anchor},
            )
            for basis, close in (
                ("split-adjusted-dividend-unadjusted", 100 + day * 2),
                ("unadjusted", 999),
            ):
                session.execute(
                    text(
                        "INSERT INTO daily_bars VALUES (:id,:day,'massive',:basis,"
                        "100,:close,1000,99,:known,:hash,'VALID',true)"
                    ),
                    {
                        "id": instrument,
                        "day": opened.date(),
                        "basis": basis,
                        "close": close,
                        "known": closed,
                        "hash": str(day) * 64,
                    },
                )
            session.execute(
                text(
                    "INSERT INTO daily_bar_revisions VALUES (:id,:day,'massive',"
                    "'split-adjusted-dividend-unadjusted',100,888,999,99,:known,:hash)"
                ),
                {
                    "id": instrument,
                    "day": opened.date(),
                    "known": now + timedelta(days=1),
                    "hash": "f" * 64,
                },
            )
        result = _price_path(session, symbol="XYZ", anchor=anchor, as_of=now)
        assert result["status"] == "COMPLETE"
        assert result["raw_price_change_fraction"] == "0.1"
        assert result["adjustment_basis"] == "split-adjusted-dividend-unadjusted"
        early = _price_path(session, symbol="XYZ", anchor=anchor, as_of=anchor + timedelta(days=3))
        assert early["status"] == "INCOMPLETE" and "raw_price_change_fraction" not in early
        assert (
            _price_path(session, symbol="PORTFOLIO", anchor=anchor, as_of=now)["status"]
            == "UNASSESSABLE"
        )


def test_followup_reserves_mature_reports_under_daily_cadence(factory):
    days = tuple(date(2026, 9, day) for day in (1, 2, 3, 4, 8, 9, 10, 11, 14, 15, 16, 17))
    asof = datetime(2026, 9, 11, 22, tzinfo=UTC)
    known = datetime(2026, 8, 31, tzinfo=UTC)
    instrument = uuid4()
    identifiers = [uuid4() for _ in range(7)]
    with factory.begin() as session:
        session.execute(
            text(
                "CREATE TEMP TABLE advisor_reports(id uuid,signal_session date,"
                "strategy_id text,strategy_version text,created_at timestamptz,report jsonb) "
                "ON COMMIT DROP"
            )
        )
        session.execute(
            text(
                "CREATE TEMP TABLE market_sessions(session_date date,open_at timestamptz,"
                "close_at timestamptz,ingested_at timestamptz) ON COMMIT DROP"
            )
        )
        session.execute(text("CREATE TEMP TABLE instruments(id uuid,symbol text) ON COMMIT DROP"))
        session.execute(
            text(
                "CREATE TEMP TABLE daily_bars(instrument_id uuid,session_date date,"
                "provider text,adjustment_basis text,open numeric,close numeric,"
                "high numeric,low numeric,ingested_at timestamptz,raw_content_hash text,"
                "quality_status text,is_complete bool) "
                "ON COMMIT DROP"
            )
        )
        session.execute(
            text(
                "CREATE TEMP TABLE daily_bar_revisions(instrument_id uuid,"
                "session_date date,provider text,adjustment_basis text,open numeric,close numeric,"
                "high numeric,low numeric,observed_at timestamptz,raw_content_hash text) "
                "ON COMMIT DROP"
            )
        )
        session.execute(text("INSERT INTO instruments VALUES (:id,'XYZ')"), {"id": instrument})
        for index, day in enumerate(days):
            opened = datetime.combine(day, datetime.min.time(), tzinfo=UTC) + timedelta(hours=13)
            closed = opened + timedelta(hours=7)
            session.execute(
                text("INSERT INTO market_sessions VALUES (:day,:open,:close,:known)"),
                {"day": day, "open": opened, "close": closed, "known": known},
            )
            session.execute(
                text(
                    "INSERT INTO daily_bars VALUES (:id,:day,'massive',"
                    "'split-adjusted-dividend-unadjusted',100,:close,120,90,:known,:hash,'VALID',true)"
                ),
                {
                    "id": instrument,
                    "day": day,
                    "close": 101 + index,
                    "known": closed,
                    "hash": hashlib.sha256(str(day).encode()).hexdigest(),
                },
            )
            if index < 7:
                published = closed + timedelta(minutes=10)
                session.execute(
                    text(
                        "INSERT INTO advisor_reports VALUES "
                        "(:id,:day,'test','daily-maturity',:at,CAST(:report AS jsonb))"
                    ),
                    {
                        "id": identifiers[index],
                        "day": day,
                        "at": published,
                        "report": _json(
                            {
                                "event_assessment_published_at": published.isoformat(),
                                "event_analysis": {
                                    "assessments": [
                                        {
                                            "symbol": "XYZ",
                                            "horizon_sessions": 5,
                                            "interpretation": "Saved bounded hypothesis",
                                        }
                                    ]
                                },
                            }
                        ),
                    },
                )
        report = _read(session, "daily-maturity", asof.date(), asof, asof)
        priors = report["prior_assessments"]
        # Latest three daily reports are all immature. Reserve two slots for the
        # most recent genuinely mature checkpoints, plus the latest pending one.
        assert [item["report_id"] for item in priors] == [
            str(identifiers[2]),
            str(identifiers[1]),
            str(identifiers[6]),
        ]
        paths = [item["assessments"][0]["subsequent_price_path"] for item in priors]
        assert [path["status"] for path in paths] == ["COMPLETE", "COMPLETE", "INCOMPLETE"]
        assert len(priors) == 3
