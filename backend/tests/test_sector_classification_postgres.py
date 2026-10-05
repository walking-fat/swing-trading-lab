"""W-03: archived holdings files and a per-session frozen classification (PostgreSQL)."""

from __future__ import annotations

import hashlib
import os
from datetime import UTC, date, datetime

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from swing_trading_assistant.persistence.champion import PostgresChampionRepository
from swing_trading_assistant.portfolio_policy import SectorPolicyAdmissionDelta
from swing_trading_assistant.sector_classification import (
    SECTOR_ETFS,
    SectorHoldingsFetch,
    SectorHoldingsFetchFailure,
    SectorHoldingsFile,
    holdings_url,
)

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
    reason="requires migrated isolated PostgreSQL integration database",
)

FETCHED = datetime(2053, 3, 3, 21, tzinfo=UTC)
MEMBERS = (
    ("NVDA", "core_technology"), ("JPM", "dynamic_candidate"),
    ("XLK", "technology_etf"), ("NEWCO", "dynamic_candidate"),
)


def _file(etf: str, members: set[str], day: str) -> SectorHoldingsFile:
    content = f"{etf}:{day}:{sorted(members)}".encode()
    padded = {*members, *(f"Z{etf}{chr(65 + index)}" for index in range(15))}
    return SectorHoldingsFile(
        etf=etf, source_url=holdings_url(etf), fetched_at=FETCHED,
        sha256=hashlib.sha256(content).hexdigest(), members=frozenset(padded),
        content=content,
    )


def test_classification_is_archived_frozen_and_carried_over_a_missing_file() -> None:
    engine = create_engine(os.environ["DATABASE_URL"])
    with engine.connect() as connection:
        transaction = connection.begin()
        factory = sessionmaker(bind=connection, class_=Session,
                               join_transaction_mode="create_savepoint")
        repository = PostgresChampionRepository(factory)
        first, second = date(2053, 3, 3), date(2053, 3, 4)
        try:
            complete = SectorHoldingsFetch(
                files=tuple(
                    _file(etf, {"NVDA"} if etf == "XLK" else {"JPM"} if etf == "XLF" else set(),
                          "d1")
                    for etf in SECTOR_ETFS
                ),
                failures=(),
            )
            assert repository.sector_classification_for_session(signal_session=first) is None
            frozen = repository.persist_sector_classification(
                signal_session=first, members=MEMBERS, fetch=complete, recorded_at=FETCHED,
            )
            assert {key: value.canonical_sector for key, value in frozen.items()} == {
                "NVDA": "xlk", "JPM": "xlf", "XLK": None, "NEWCO": "unknown",
            }
            # A recompute returns the frozen result, whatever is fetched later.
            again = repository.persist_sector_classification(
                signal_session=first, members=MEMBERS,
                fetch=SectorHoldingsFetch(files=(), failures=()), recorded_at=FETCHED,
            )
            assert again == frozen
            assert repository.sector_classification_for_session(signal_session=first) == frozen

            # Next session: XLF is unavailable; NEWCO now appears in XLK.
            partial = SectorHoldingsFetch(
                files=tuple(
                    _file(etf, {"NVDA", "NEWCO"} if etf == "XLK" else set(), "d2")
                    for etf in SECTOR_ETFS if etf != "XLF"
                ),
                failures=(SectorHoldingsFetchFailure(
                    "XLF", holdings_url("XLF"), "HTTP_503", FETCHED),),
            )
            later = repository.persist_sector_classification(
                signal_session=second, members=MEMBERS, fetch=partial, recorded_at=FETCHED,
            )
            assert later["NVDA"] == frozen["NVDA"]  # same sector, source hash and date
            assert later["JPM"] == frozen["JPM"]
            assert later["NEWCO"].status == "UNKNOWN"  # never inferred from 10 of 11

            with factory() as session:
                files = session.execute(text(
                    "SELECT count(*) FROM sector_holdings_files"
                )).scalar_one()
                runs = session.execute(text(
                    "SELECT signal_session, complete, failures FROM sector_classification_runs "
                    "ORDER BY signal_session"
                )).all()
                archived = session.execute(text(
                    "SELECT count(*) FROM raw_provider_payloads WHERE provider = 'ssga'"
                )).scalar_one()
            assert files == 21 and archived == 21
            assert [(row[0], row[1]) for row in runs] == [(first, True), (second, False)]
            assert runs[1][2][0]["reason"] == "HTTP_503"

            repository.record_sector_policy_delta(
                signal_session=second,
                delta=SectorPolicyAdmissionDelta(("A",), ("A", "B"), {}, ("B",), {"xlk": 2}),
                active=False, recorded_at=FETCHED,
            )
            with factory() as session:
                recorded = session.execute(text(
                    "SELECT event_data FROM audit_events "
                    "WHERE action = 'CHAMPION_SECTOR_POLICY_DELTA_RECORDED'"
                )).scalar_one()
            assert recorded["newly_allowed"] == ["B"]
            with factory() as session, pytest.raises(Exception, match="append|journal|immutable"):
                session.execute(text("DELETE FROM sector_classifications"))
        finally:
            transaction.rollback()
    engine.dispose()
