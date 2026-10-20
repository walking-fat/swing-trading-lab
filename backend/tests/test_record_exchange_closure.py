"""W-05c: the closure recording tool required by docs/24 prerequisite P12.

No network: the broker client and the notice fetch are fakes or
``httpx.MockTransport``. The PostgreSQL case is gated like the other
integration tests and runs inside a transaction that is rolled back.
"""

from __future__ import annotations

import inspect
import json
import os
import uuid
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from test_shadow_generation_closures import PROVIDER, WEEKDAY, _rows, confirm

from scripts import record_exchange_closure as tool
from swing_trading_assistant.brokers.alpaca import AlpacaPaperClient, AlpacaPaperError
from swing_trading_assistant.config import Settings, is_production_database_url
from swing_trading_assistant.strategy.shadow_generation import GenerationCalendar
from swing_trading_assistant.strategy.shadow_generation_closures import (
    CLOSURE_CALENDAR_RESPONSE_FAILED,
    CLOSURE_DATE_IS_SESSION,
    CLOSURE_LIMIT_EXCEEDED,
    CLOSURE_NOT_FROZEN_SESSION,
    CLOSURE_NOTICE_DATE_MISSING,
    CLOSURE_NOTICE_MISSING,
    CLOSURE_REFUSAL_CODES,
    MAXIMUM_CONFIRMED_CLOSURES,
    ClosureEvidence,
    ClosureRefused,
    GenerationClosure,
    notice_mentions_date,
    validate_closure_evidence,
)

GENERATION = uuid.UUID("5c0c1a5e-0000-4000-8000-00000000c105")
INDEX = 500
DAY = WEEKDAY.session(INDEX).session_date
# A distinctive database clock, far from the process clock of any test run.
DB_NOW = WEEKDAY.session(INDEX).open_at - timedelta(hours=11, minutes=17, seconds=3)
PRODUCTION_URL = "postgresql+psycopg://swing:secret@postgres:5432/swing"


def _notice(day: date = DAY) -> bytes:
    return (
        "<html><body><h1>NYSE&nbsp;notice</h1><p>The NYSE will close on "
        f"<b>{day:%A}, {day:%B} {day.day}, {day.year}</b> in observance of a national "
        "day of mourning.</p></body></html>"
    ).encode()


def _live_body(day: date = DAY, *, listed: bool = False) -> bytes:
    start, end = day - timedelta(days=7), day + timedelta(days=7)
    return _rows(item for item in PROVIDER if start <= item <= end and (listed or item != day))


class FakeCalendar:
    """The broker's raw calendar read; records every request."""

    def __init__(self, body: bytes | None = None, *, error: Exception | None = None) -> None:
        self.body = body
        self.error = error
        self.calls: list[tuple[date, date]] = []

    def calendar_response(self, start: date, end: date) -> tuple[int, bytes]:
        self.calls.append((start, end))
        if self.error is not None:
            raise self.error
        return 200, self.body if self.body is not None else _live_body(start + timedelta(days=7))


class FakeDatabase:
    """In-memory stand-in for the Postgres path (the real one is tested below).

    It applies the real pure validation and reports its own clock as
    ``recorded_at``, as the Postgres implementation does with ``SELECT now()``.
    """

    def __init__(
        self,
        *,
        calendar: GenerationCalendar = WEEKDAY,
        now: datetime = DB_NOW,
        prior: tuple[GenerationClosure, ...] = (),
    ) -> None:
        self.calendar_value = calendar
        self.now = now
        self.rows: list[GenerationClosure] = list(prior)
        self.clock_reads = 0

    def clock(self) -> datetime:
        self.clock_reads += 1
        return self.now

    def resolve_generation(self, reference: str) -> uuid.UUID:
        if reference in {"latest", str(GENERATION)}:
            return GENERATION
        raise ClosureRefused(tool.TOOL_GENERATION_UNKNOWN, "No such registered generation.")

    def calendar(self, generation_id: uuid.UUID) -> GenerationCalendar:
        return self.calendar_value

    def record(
        self,
        generation_id: uuid.UUID,
        evidence: ClosureEvidence,
        *,
        dry_run: bool,
        before_commit: Callable[[tool.StoredOutcome], None],
    ) -> tool.StoredOutcome:
        closure = validate_closure_evidence(
            self.calendar_value, evidence, recorded_at=self.now, prior=tuple(self.rows)
        )
        outcome = tool.StoredOutcome(
            closure=closure, ordinal=len(self.rows) + 1, recorded_at=self.now,
            already_recorded=False, recorded_count=len(self.rows) + 1,
        )
        before_commit(outcome)
        if not dry_run:
            self.rows.append(closure)
        return outcome

    def status(self, generation_id: uuid.UUID) -> list[dict[str, Any]]:
        return [
            {
                "closure_ordinal": ordinal, "session_date": item.session_date,
                "original_index": item.original_index,
                "calendar_response_sha256": item.calendar_response_hash,
                "notice_sha256": item.notice_hash, "calendar_fetched_at": item.fetched_at,
                "notice_fetched_at": item.fetched_at, "calendar_source": item.calendar_source,
                "notice_source": item.notice_source, "recorded_at": item.recorded_at,
                "record_hash": "f" * 64,
            }
            for ordinal, item in enumerate(self.rows, start=1)
        ]


class UntouchableDatabase:
    """Any database access fails the test: the guard must stop the tool first."""

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"database.{name} must not be reached")


def _notice_file(tmp_path: Path, content: bytes | None = None, name: str = "notice.html") -> Path:
    path = tmp_path / "input" / name
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(_notice() if content is None else content)
    return path


def _record(tmp_path: Path, *, database: Any, calendar: Any = None, notice: bytes | None = None,
            dry_run: bool = False, day: date = DAY) -> dict[str, Any]:
    return tool.record_closure(
        database=database,
        calendar_client=calendar or FakeCalendar(),
        generation="latest",
        day=day,
        notice=str(_notice_file(tmp_path, notice)),
        notice_source="https://www.nyse.com/notice/closure",
        dry_run=dry_run,
        archive_root=tmp_path / "closures",
    )


def _files(root: Path) -> list[str]:
    if not root.exists():
        return []
    return sorted(str(path.relative_to(root)) for path in root.rglob("*") if path.is_file())


# --- the new refusal code and the notice text check -----------------------------


def test_notice_date_missing_is_a_stable_refusal_code() -> None:
    assert CLOSURE_NOTICE_DATE_MISSING == "SHADOW_GENERATION_CLOSURE_NOTICE_DATE_MISSING"
    assert CLOSURE_NOTICE_DATE_MISSING in CLOSURE_REFUSAL_CODES


@pytest.mark.parametrize("text", [
    "Closed on 2027-03-05.",
    "Thursday, March 5, 2027: markets closed",
    "march 05, 2027",
    "March 5,2027",
    "Closed 5 March 2027.",
    "closed 05 March, 2027",
    "<td>March&nbsp;5,</td>\n<td> 2027</td>",
])
def test_notice_names_the_date_in_one_of_three_forms(text: str) -> None:
    assert notice_mentions_date(text.encode(), date(2027, 3, 5))


@pytest.mark.parametrize("text", [
    "Markets closed in observance of a national day of mourning.",
    "Closed Friday, March 5.",  # no year
    "Closed 03/05/2027.",  # numeric form is ambiguous
    "Closed Mar. 5, 2027.",  # abbreviated month
    "Closed March 15, 2027.",
    "Closed March 25, 2027.",
    "Closed 15 March 2027.",
    "Closed 2027-03-15.",
    "Closed 2027-03-055.",
    "Closed March 5, 20271.",
])
def test_notice_without_the_date_does_not_count(text: str) -> None:
    assert not notice_mentions_date(text.encode(), date(2027, 3, 5))


def test_a_notice_without_the_date_is_refused_and_nothing_is_stored(tmp_path: Path) -> None:
    database = FakeDatabase()
    report = _record(tmp_path, database=database,
                     notice=b"<p>NYSE: markets closed for a national day of mourning.</p>")
    assert report["result"] == "REFUSED"
    assert report["reason_code"] == CLOSURE_NOTICE_DATE_MISSING
    assert report["stored"] is False
    assert database.rows == []
    assert _files(tmp_path / "closures") == []
    # The notice was still hashed, so the refusal is attributable.
    assert len(report["notice"]["sha256"]) == 64


# --- no caller-supplied calendar, fetch time or recorded_at ------------------------


def test_a_fabricated_archive_without_a_live_fetch_is_refused(tmp_path: Path) -> None:
    # An operator prepares a self-consistent archive that claims the closure.
    fabricated = tmp_path / "closures" / str(GENERATION) / DAY.isoformat()
    fabricated.mkdir(parents=True)
    (fabricated / "calendar.json").write_bytes(_live_body())
    (fabricated / "evidence.json").write_text(json.dumps({"session_date": DAY.isoformat()}))
    before = {path: path.read_bytes() for path in fabricated.iterdir()}
    database = FakeDatabase()
    # The live read fails: the archive on disk is never a substitute.
    failing = FakeCalendar(error=AlpacaPaperError("Alpaca Paper read calendar request failed."))
    report = _record(tmp_path, database=database, calendar=failing)
    assert failing.calls == [(DAY - timedelta(days=7), DAY + timedelta(days=7))]
    assert report["result"] == "REFUSED"
    assert report["reason_code"] == CLOSURE_CALENDAR_RESPONSE_FAILED
    # The live read shows the market open that day: refused despite the fake archive.
    report = _record(tmp_path, database=database, calendar=FakeCalendar(_live_body(listed=True)))
    assert report["reason_code"] == CLOSURE_DATE_IS_SESSION
    assert database.rows == []
    assert {path: path.read_bytes() for path in fabricated.iterdir()} == before
    # There is no way to hand the tool a calendar payload or a recorded time.
    parameters = set(inspect.signature(tool.record_closure).parameters)
    assert parameters == {
        "database", "calendar_client", "generation", "day", "notice", "notice_source",
        "dry_run", "archive_root", "notice_transport",
    }
    for flag in ("--calendar", "--calendar-file", "--calendar-response", "--recorded-at",
                 "--now", "--fetched-at"):
        with pytest.raises(SystemExit):
            tool.parser().parse_args([
                "record", "--generation", "latest", "--date", DAY.isoformat(),
                "--notice", "n.html", flag, "x",
            ])


def test_recorded_at_and_fetch_times_come_from_the_database_clock(tmp_path: Path) -> None:
    database = FakeDatabase()
    report = _record(tmp_path, database=database)
    assert report["result"] == "RECORDED", report
    assert database.clock_reads == 2  # one per source fetch
    assert report["recorded_at"] == DB_NOW.isoformat()
    assert report["calendar"]["fetched_at"] == DB_NOW.isoformat()
    assert report["notice"]["fetched_at"] == DB_NOW.isoformat()
    assert database.rows[0].recorded_at == DB_NOW
    stored = json.loads(Path(report["archive"]["files"]["evidence.json"]["path"]).read_text())
    assert stored["recorded_at"] == DB_NOW.isoformat()
    assert stored["dry_run"] is False and stored["stored"] is True
    # The process clock is nowhere in the record.
    assert abs(datetime.now(UTC) - DB_NOW) > timedelta(days=30)


def test_a_successful_record_archives_both_bodies_with_their_hashes(tmp_path: Path) -> None:
    database = FakeDatabase()
    report = _record(tmp_path, database=database)
    directory = tmp_path / "closures" / str(GENERATION) / DAY.isoformat()
    assert report["archive"]["directory"] == str(directory)
    assert _files(directory) == ["calendar.json", "evidence.json", "notice.html"]
    assert (directory / "calendar.json").read_bytes() == _live_body()
    assert (directory / "notice.html").read_bytes() == _notice()
    assert report["calendar"]["sha256"] == database.rows[0].calendar_response_hash
    assert report["notice"]["sha256"] == database.rows[0].notice_hash
    assert report["calendar"]["request_start"] == (DAY - timedelta(days=7)).isoformat()
    assert report["original_index"] == INDEX
    assert report["closure_ordinal"] == 1
    assert report["closures_remaining"] == MAXIMUM_CONFIRMED_CLOSURES - 1
    assert report["notice"]["source"] == "https://www.nyse.com/notice/closure"
    assert oct((directory / "evidence.json").stat().st_mode & 0o777) == "0o600"


def test_a_date_outside_the_frozen_calendar_is_refused_before_any_fetch(
    tmp_path: Path,
) -> None:
    calendar = FakeCalendar()
    saturday = DAY + timedelta(days=(5 - DAY.weekday()) % 7 or 7)
    report = _record(tmp_path, database=FakeDatabase(), calendar=calendar, day=saturday)
    assert report["reason_code"] == CLOSURE_NOT_FROZEN_SESSION
    assert calendar.calls == []


# --- limits and the dry run ---------------------------------------------------------


def _five_prior() -> tuple[GenerationClosure, ...]:
    prior: tuple[GenerationClosure, ...] = ()
    for index in (100, 300, 700, 900, 1000):
        prior = (*prior, confirm(WEEKDAY, index, prior=prior))
    return prior


def test_a_sixth_closure_is_refused_and_nothing_is_archived(tmp_path: Path) -> None:
    database = FakeDatabase(prior=_five_prior())
    for dry_run in (True, False):
        report = _record(tmp_path, database=database, dry_run=dry_run)
        assert report["result"] == "REFUSED"
        assert report["reason_code"] == CLOSURE_LIMIT_EXCEEDED
    assert len(database.rows) == MAXIMUM_CONFIRMED_CLOSURES
    assert _files(tmp_path / "closures") == []


def test_dry_run_stores_nothing_and_prints_the_would_be_ordinal(tmp_path: Path) -> None:
    prior = _five_prior()[:2]
    database = FakeDatabase(prior=prior)
    report = _record(tmp_path, database=database, dry_run=True)
    assert report["result"] == "DRY_RUN"
    assert report["stored"] is False
    assert report["closure_ordinal"] == 3
    assert "rolled back" in report["note"]
    assert database.rows == list(prior)
    base = tmp_path / "closures" / str(GENERATION) / DAY.isoformat()
    assert _files(base) == ["dry-run/calendar.json", "dry-run/evidence.json",
                            "dry-run/notice.html"]
    rehearsal = json.loads((base / "dry-run" / "evidence.json").read_text())
    assert rehearsal["dry_run"] is True and rehearsal["stored"] is False
    # The real record then gets exactly that ordinal.
    real = _record(tmp_path, database=database)
    assert real["result"] == "RECORDED" and real["closure_ordinal"] == 3
    assert "calendar.json" in _files(base)


def test_status_lists_closures_and_the_count_remaining(tmp_path: Path) -> None:
    database = FakeDatabase(prior=_five_prior()[:2])
    report = tool.closure_status(database=database, generation="latest",
                                 archive_root=tmp_path / "closures")
    assert report["result"] == "OK"
    assert [item["closure_ordinal"] for item in report["closures"]] == [1, 2]
    assert report["closures_remaining"] == 3
    assert report["closures"][0]["session_date"] == WEEKDAY.session(100).session_date.isoformat()
    unknown = tool.closure_status(database=database, generation=str(uuid.uuid4()))
    assert unknown["reason_code"] == tool.TOOL_GENERATION_UNKNOWN


# --- environment guards ---------------------------------------------------------------


def _settings(**env: str) -> Settings:
    return Settings.from_env(env)


def test_production_database_url_shape() -> None:
    assert is_production_database_url(PRODUCTION_URL)
    assert is_production_database_url("postgresql+psycopg://swing:swing@postgres/swing")
    for url in (
        "postgresql+psycopg://swing:x@integration-postgres:5432/swing_ui_positions_abc",
        "postgresql+psycopg://swing:swing@localhost:5432/swing",
        "postgresql+psycopg://swing:swing@127.0.0.1:5432/swing",
        "postgresql+psycopg://swing:swing@postgres:5433/swing",
        "postgresql+psycopg://swing:swing@postgres:5432/swing_restore",
        "postgresql://swing:swing@postgres:5432/swing",
        "postgresql+psycopg://swing:swing@postgres:5432/swing?host=/tmp",
        "postgresql+psycopg://swing:swing@postgres:notaport/swing",
    ):
        assert not is_production_database_url(url), url
    assert _settings(SWING_ENVIRONMENT="production", DATABASE_URL=PRODUCTION_URL).is_production
    assert _settings(SWING_ENVIRONMENT="Production ", DATABASE_URL=PRODUCTION_URL).is_production
    assert not _settings(DATABASE_URL=PRODUCTION_URL).is_production
    assert not _settings(SWING_ENVIRONMENT="staging", DATABASE_URL=PRODUCTION_URL).is_production
    assert not _settings(
        SWING_ENVIRONMENT="production",
        DATABASE_URL="postgresql+psycopg://swing:swing@localhost:5432/swing",
    ).is_production


def test_guard_refuses_a_worktree_or_a_non_production_database_unless_dry_run(
    tmp_path: Path,
) -> None:
    production = _settings(SWING_ENVIRONMENT="production", DATABASE_URL=PRODUCTION_URL)
    local = _settings()
    checkout = tmp_path / "opt" / "swing-trading-assistant"
    worktree = tmp_path / "repo" / ".claude" / "worktrees" / "agent-x"
    script = checkout / "backend" / "scripts" / "record_exchange_closure.py"
    for path in (checkout, worktree):
        path.mkdir(parents=True)
    cases = (
        (production, checkout, script, None),
        (production, worktree, script, tool.TOOL_WORKTREE),
        (production, checkout, worktree / "backend" / "scripts" / "x.py", tool.TOOL_WORKTREE),
        (local, checkout, script, tool.TOOL_NOT_PRODUCTION),
    )
    for settings, cwd, path, expected in cases:
        refusal = tool.environment_refusal(settings=settings, cwd=cwd, script=path,
                                           dry_run=False)
        assert (refusal.reason_code if refusal else None) == expected
        assert tool.environment_refusal(settings=settings, cwd=cwd, script=path,
                                        dry_run=True) is None


def test_main_stops_at_the_guard_before_any_database_or_provider_access(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    worktree = tmp_path / ".claude" / "worktrees" / "agent-x"
    worktree.mkdir(parents=True)
    arguments = ["record", "--generation", "latest", "--date", DAY.isoformat(),
                 "--notice", str(_notice_file(tmp_path)),
                 "--archive-root", str(tmp_path / "closures")]
    calendar = FakeCalendar()
    for env, cwd, code in (
        ({"SWING_ENVIRONMENT": "production", "DATABASE_URL": PRODUCTION_URL}, worktree,
         tool.TOOL_WORKTREE),
        ({"DATABASE_URL": "postgresql+psycopg://swing:swing@localhost:5432/swing"}, tmp_path,
         tool.TOOL_NOT_PRODUCTION),
    ):
        status = tool.main(arguments, env=env, cwd=cwd, script=tmp_path / "x.py",
                           database=UntouchableDatabase(), calendar_client=calendar)
        report = json.loads(capsys.readouterr().out)
        assert status == 1
        assert report["reason_code"] == code and report["stored"] is False
    assert calendar.calls == []
    assert _files(tmp_path / "closures") == []


def test_main_dry_run_runs_anywhere_and_exits_zero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    worktree = tmp_path / ".claude" / "worktrees" / "agent-x"
    worktree.mkdir(parents=True)
    database = FakeDatabase()
    status = tool.main(
        ["record", "--generation", "latest", "--date", DAY.isoformat(),
         "--notice", str(_notice_file(tmp_path)), "--dry-run",
         "--archive-root", str(tmp_path / "closures")],
        env={}, cwd=worktree, script=worktree / "x.py", database=database,
        calendar_client=FakeCalendar(),
    )
    report = json.loads(capsys.readouterr().out)
    assert status == 0, report
    assert report["result"] == "DRY_RUN" and report["closure_ordinal"] == 1
    assert database.rows == []
    refused = tool.main(
        ["record", "--generation", "latest", "--date", DAY.isoformat(),
         "--notice", str(_notice_file(tmp_path, b"no date here")), "--dry-run",
         "--archive-root", str(tmp_path / "other")],
        env={}, cwd=worktree, script=worktree / "x.py", database=database,
        calendar_client=FakeCalendar(),
    )
    assert refused == 1
    assert json.loads(capsys.readouterr().out)["reason_code"] == CLOSURE_NOTICE_DATE_MISSING


# --- the notice fetch (MockTransport; no network) ---------------------------------------


def _transport(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.MockTransport:
    return httpx.MockTransport(handler)


def test_https_notice_is_fetched_hashed_and_typed() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, content=_notice(),
                              headers={"content-type": "text/html; charset=utf-8"})

    fetched = tool.fetch_notice("https://www.nyse.com/notice", transport=_transport(handler))
    assert fetched.content == _notice() and fetched.extension == "html"
    assert fetched.source == "https://www.nyse.com/notice"
    assert [request.method for request in seen] == ["GET"]


@pytest.mark.parametrize("handler", [
    lambda request: httpx.Response(404, content=b"missing"),
    lambda request: httpx.Response(200, content=b""),
    lambda request: httpx.Response(200, content=b"x" * (tool.NOTICE_MAX_BYTES + 1)),
    lambda request: httpx.Response(
        302, headers={"location": "http://www.nyse.com/plain"}
    ) if request.url.scheme == "https" else httpx.Response(200, content=b"2027-03-05"),
])
def test_https_notice_failures_are_refused(
    handler: Callable[[httpx.Request], httpx.Response],
) -> None:
    with pytest.raises(ClosureRefused) as raised:
        tool.fetch_notice("https://www.nyse.com/notice", transport=_transport(handler))
    assert raised.value.reason_code == CLOSURE_NOTICE_MISSING


def test_transport_error_and_non_https_references_are_refused(tmp_path: Path) -> None:
    def broken(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("timed out", request=request)

    for reference, kwargs in (
        ("https://www.nyse.com/notice", {"transport": _transport(broken)}),
        ("http://www.nyse.com/notice", {}),
        ("ftp://example.com/notice", {}),
        ("https://www.nyse.com/notice", {"source": "https://elsewhere"}),
        (str(tmp_path / "missing.html"), {}),
    ):
        with pytest.raises(ClosureRefused) as raised:
            tool.fetch_notice(reference, **kwargs)  # type: ignore[arg-type]
        assert raised.value.reason_code == CLOSURE_NOTICE_MISSING
    big = tmp_path / "big.txt"
    big.write_bytes(b"x" * (tool.NOTICE_MAX_BYTES + 1))
    with pytest.raises(ClosureRefused):
        tool.fetch_notice(str(big))


def test_notice_file_keeps_its_type_and_names_its_source(tmp_path: Path) -> None:
    path = _notice_file(tmp_path, b"2027-03-05", name="saved.pdf")
    fetched = tool.fetch_notice(str(path), source="https://www.nyse.com/notice.pdf")
    assert fetched.extension == "pdf" and fetched.source == "https://www.nyse.com/notice.pdf"
    assert tool.fetch_notice(str(path)).source == f"file:{path.resolve()}"
    assert tool.fetch_notice(str(_notice_file(tmp_path, b"x", name="n.weird"))).extension == "bin"


def test_alpaca_calendar_response_returns_the_raw_body_byte_for_byte() -> None:
    raw = b'[ {"date":"2027-03-04","open":"09:30","close":"16:00"} ]\n'
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, content=raw)

    client = AlpacaPaperClient("key", "secret", transport=_transport(handler))
    try:
        assert client.calendar_response(date(2027, 2, 26), date(2027, 3, 12)) == (200, raw)
    finally:
        client.close()
    assert seen[0].method == "GET" and seen[0].url.path == "/v2/calendar"
    assert dict(seen[0].url.params) == {"start": "2027-02-26", "end": "2027-03-12"}

    failing = AlpacaPaperClient(
        "key", "secret", transport=_transport(lambda request: httpx.Response(403))
    )
    try:
        with pytest.raises(AlpacaPaperError):
            failing.calendar_response(date(2027, 2, 26), date(2027, 3, 12))
    finally:
        failing.close()


# --- PostgreSQL: a real insert on a fixture generation ------------------------------------


@pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
    reason="requires the migrated PostgreSQL integration service",
)
def test_postgres_tool_records_on_a_fixture_generation_with_the_server_clock(
    tmp_path: Path,
) -> None:
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import sessionmaker

    from swing_trading_assistant.strategy.shadow_generation import canonical_json

    engine = create_engine(os.environ["DATABASE_URL"])
    generation_id = uuid.uuid4()
    frozen_at = WEEKDAY.sessions[0].open_at - timedelta(days=1)
    with engine.connect() as connection, connection.begin() as transaction:
        try:
            connection.execute(
                text("""
                    INSERT INTO paper_shadow_generation_manifests
                      (generation_id, strategy_id, lifecycle_version, manifest_hash, manifest,
                       registration_doc_path, registration_doc_hash, b0_documented_hash,
                       b0_active_authority_hash, b0_active_strategy_version,
                       b0_is_research_reference, frozen_calendar_hash, frozen_calendar,
                       start_session, admission_end_session, terminal_session, state,
                       frozen_at, created_at)
                    VALUES (:id, :strategy, 'shadow-generation-v2', :hash, '{}'::jsonb,
                            'docs/24-shadow-generation-1.md', :doc, :b0, :b0, 'v1', false,
                            :cal, CAST(:calendar AS jsonb), :start, :end, :terminal,
                            'FROZEN', :frozen_at, :frozen_at)
                """),
                {
                    "id": generation_id, "strategy": f"w05c-{generation_id.hex[:8]}",
                    "hash": generation_id.hex * 2, "doc": "b" * 64, "b0": "c" * 64,
                    "cal": WEEKDAY.calendar_hash, "calendar": canonical_json(WEEKDAY.as_json()),
                    "start": WEEKDAY.start_session, "end": WEEKDAY.admission_end_session,
                    "terminal": WEEKDAY.terminal_session, "frozen_at": frozen_at,
                },
            )
            server_now = connection.execute(text("SELECT now()")).scalar_one().astimezone(UTC)
            factory = sessionmaker(bind=connection, join_transaction_mode="create_savepoint")
            database = tool.PostgresClosureDatabase(factory)
            assert database.clock() == server_now

            def count() -> int:
                return int(connection.execute(
                    text("SELECT count(*) FROM paper_shadow_generation_closures "
                         "WHERE generation_id = :id"), {"id": generation_id},
                ).scalar_one())

            def run(index: int, *, dry_run: bool = False) -> dict[str, Any]:
                day = WEEKDAY.session(index).session_date
                return tool.record_closure(
                    database=database, calendar_client=FakeCalendar(_live_body(day)),
                    generation=str(generation_id), day=day,
                    notice=str(_notice_file(tmp_path, _notice(day), name=f"{index}.html")),
                    notice_source="https://www.nyse.com/notice", dry_run=dry_run,
                    archive_root=tmp_path / "closures",
                )

            # Dry run on the fixture generation: the insert happens and is rolled back.
            rehearsal = run(INDEX, dry_run=True)
            assert rehearsal["result"] == "DRY_RUN", rehearsal
            assert rehearsal["closure_ordinal"] == 1
            assert count() == 0
            # The real record: recorded_at is the server's now(), not the process clock.
            recorded = run(INDEX)
            assert recorded["result"] == "RECORDED", recorded
            assert recorded["closure_ordinal"] == 1 and count() == 1
            assert recorded["recorded_at"] == server_now.isoformat()
            row = connection.execute(
                text("SELECT recorded_at, calendar_fetched_at, notice_fetched_at, "
                     "calendar_response, notice_content, record_hash "
                     "FROM paper_shadow_generation_closures WHERE generation_id = :id"),
                {"id": generation_id},
            ).mappings().one()
            assert row["recorded_at"] == server_now
            assert row["calendar_fetched_at"] == row["notice_fetched_at"] == server_now
            assert bytes(row["calendar_response"]) == _live_body(DAY)
            assert bytes(row["notice_content"]) == _notice(DAY)
            assert row["record_hash"] == recorded["record_hash"]
            # An identical retry returns the stored record and writes nothing.
            again = run(INDEX)
            assert again["result"] == "ALREADY_RECORDED" and again["closure_ordinal"] == 1
            assert count() == 1
            status = tool.closure_status(database=database, generation=str(generation_id))
            assert status["closures_recorded"] == 1 and status["closures_remaining"] == 4
            for ordinal, index in enumerate((100, 300, 700, 900), start=2):
                report = run(index)
                assert report["closure_ordinal"] == ordinal, report
            assert count() == MAXIMUM_CONFIRMED_CLOSURES
            for dry_run in (True, False):
                sixth = run(1000, dry_run=dry_run)
                assert sixth["result"] == "REFUSED"
                assert sixth["reason_code"] == CLOSURE_LIMIT_EXCEEDED
            assert count() == MAXIMUM_CONFIRMED_CLOSURES
            unknown = tool.closure_status(database=database, generation=str(uuid.uuid4()))
            assert unknown["reason_code"] == tool.TOOL_GENERATION_UNKNOWN
        finally:
            transaction.rollback()
    engine.dispose()
