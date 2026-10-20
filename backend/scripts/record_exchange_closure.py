"""Record one confirmed full-exchange closure of a frozen Shadow generation (W-05c).

docs/24 prerequisite P12 (ledger N-09; W-05b, migration 0046). The coordinator
runs it on the production host before the planning cut of the session that
precedes the closure (runbook: docs/architecture-and-operations.md, "Exchange
closures"):

    python -m scripts.record_exchange_closure record --generation latest \\
        --date 2027-03-15 --notice https://www.nyse.com/... [--dry-run]
    python -m scripts.record_exchange_closure status --generation latest

The operator supplies only the date and the exchange notice reference (an HTTPS
URL, or a local file with an optional ``--notice-source``). The tool itself:

1. reads the Alpaca calendar for ``[date - 7 days, date + 7 days]`` through the
   worker's broker client and credentials (read-only endpoint) and keeps the raw
   body byte for byte; there is no way to hand it a calendar payload;
2. fetches the notice (HTTPS GET, 15 s timeout, 1 MB cap) or reads the file,
   and refuses it unless its text names the date
   (``SHADOW_GENERATION_CLOSURE_NOTICE_DATE_MISSING``);
3. hashes both, takes every fetch time and ``recorded_at`` from the database
   server clock (``SELECT now()``), never from the process clock or the caller;
4. calls ``shadow_generation_store.record_exchange_closure`` (the strategy-wide
   lock, ``validate_closure_evidence``, the append) in one transaction, then
   archives ``calendar.json``, ``notice.<ext>`` and ``evidence.json`` under
   ``backups/closures/<generation_id>/<date>/``.

Without ``--dry-run`` it refuses to run from a ``.claude/worktrees/`` checkout
or unless ``Settings.is_production`` holds (``SWING_ENVIRONMENT=production`` and
the production roles' ``DATABASE_URL``). ``--dry-run`` performs every fetch,
check and the insert, reads the ordinal, rolls the transaction back and writes
the archive under ``<date>/dry-run/``. A refusal prints its reason code, stores
nothing, writes no archive and exits 1.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Any, Protocol
from urllib.parse import urlsplit

import httpx
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from swing_trading_assistant.brokers.alpaca import AlpacaPaperClient, AlpacaPaperError
from swing_trading_assistant.config import ConfigurationError, Settings
from swing_trading_assistant.strategy.shadow_generation import GenerationCalendar
from swing_trading_assistant.strategy.shadow_generation_closures import (
    CLOSURE_CALENDAR_RESPONSE_FAILED,
    CLOSURE_NOT_FROZEN_SESSION,
    CLOSURE_NOTICE_MISSING,
    MAXIMUM_CONFIRMED_CLOSURES,
    ClosureEvidence,
    ClosureRefused,
    GenerationClosure,
    require_notice_date,
    sha256_hex,
)
from swing_trading_assistant.strategy.shadow_generation_store import (
    closure_record_hash,
    load_generation_calendar,
    load_generation_closures,
    record_exchange_closure,
)

CALENDAR_SOURCE = "alpaca:/v2/calendar"
CALENDAR_WINDOW = timedelta(days=7)
NOTICE_TIMEOUT_SECONDS = 15.0
NOTICE_MAX_BYTES = 1024 * 1024
NOTICE_MAX_REDIRECTS = 5
ARCHIVE_ROOT = Path(__file__).resolve().parents[2] / "backups" / "closures"
DRY_RUN_DIRECTORY = "dry-run"
ARCHIVE_SCHEMA = "shadow-generation-closure-archive-v1"

# Tool refusals: environment or usage, never persisted; nothing is stored.
TOOL_WORKTREE = "SHADOW_GENERATION_CLOSURE_TOOL_WORKTREE"
TOOL_NOT_PRODUCTION = "SHADOW_GENERATION_CLOSURE_TOOL_NOT_PRODUCTION"
TOOL_GENERATION_UNKNOWN = "SHADOW_GENERATION_CLOSURE_TOOL_GENERATION_UNKNOWN"
TOOL_CONFIGURATION = "SHADOW_GENERATION_CLOSURE_TOOL_CONFIGURATION"
TOOL_ARCHIVE_FAILED = "SHADOW_GENERATION_CLOSURE_TOOL_ARCHIVE_FAILED"

_NOTICE_EXTENSIONS = {
    "text/html": "html",
    "application/xhtml+xml": "html",
    "application/pdf": "pdf",
    "text/plain": "txt",
    "application/json": "json",
}
_SUFFIXES = {"html": "html", "htm": "html", "pdf": "pdf", "txt": "txt", "json": "json"}
_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}\Z")


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Database clock values must be timezone-aware.")
    return value.astimezone(UTC)


def _iso(value: datetime) -> str:
    return _utc(value).isoformat()


# --- environment guard ----------------------------------------------------------


def _in_worktree(path: Path) -> bool:
    parts = path.resolve().parts
    return any(
        parts[index] == ".claude" and parts[index + 1] == "worktrees"
        for index in range(len(parts) - 1)
    )


def environment_refusal(
    *, settings: Settings, cwd: Path, script: Path, dry_run: bool
) -> ClosureRefused | None:
    """P12: a real record runs only from a non-worktree checkout against production."""
    if dry_run:
        return None
    if _in_worktree(cwd) or _in_worktree(script):
        return ClosureRefused(
            TOOL_WORKTREE,
            "A closure is recorded from the production checkout, never a worktree "
            "(use --dry-run to rehearse).",
        )
    if not settings.is_production:
        return ClosureRefused(
            TOOL_NOT_PRODUCTION,
            "SWING_ENVIRONMENT=production and the production DATABASE_URL are required "
            "(use --dry-run against any other database).",
        )
    return None


# --- sources: the live calendar and the notice --------------------------------------


class CalendarClient(Protocol):
    def calendar_response(self, start: date, end: date) -> tuple[int, bytes]: ...


@dataclass(frozen=True, slots=True)
class CalendarRead:
    start: date
    end: date
    http_status: int
    body: bytes


def fetch_calendar(client: CalendarClient, day: date) -> CalendarRead:
    """The live provider read around ``day``; a failed read is never proof."""
    start, end = day - CALENDAR_WINDOW, day + CALENDAR_WINDOW
    try:
        status, body = client.calendar_response(start, end)
    except AlpacaPaperError as error:
        raise ClosureRefused(
            CLOSURE_CALENDAR_RESPONSE_FAILED, f"The live calendar read failed: {error}"
        ) from None
    return CalendarRead(start=start, end=end, http_status=status, body=body)


@dataclass(frozen=True, slots=True)
class FetchedNotice:
    source: str
    content: bytes
    extension: str
    content_type: str | None


def _extension(content_type: str | None, name: str) -> str:
    if content_type:
        base = content_type.split(";", 1)[0].strip().lower()
        if base in _NOTICE_EXTENSIONS:
            return _NOTICE_EXTENSIONS[base]
    return _SUFFIXES.get(PurePosixPath(name).suffix.lower().lstrip("."), "bin")


def _notice_refused(message: str) -> ClosureRefused:
    return ClosureRefused(CLOSURE_NOTICE_MISSING, message)


def _fetch_https(reference: str, transport: httpx.BaseTransport | None) -> FetchedNotice:
    deadline = time.monotonic() + NOTICE_TIMEOUT_SECONDS
    body = bytearray()
    try:
        with httpx.Client(
            timeout=httpx.Timeout(NOTICE_TIMEOUT_SECONDS),
            follow_redirects=True,
            max_redirects=NOTICE_MAX_REDIRECTS,
            transport=transport,
        ) as client, client.stream("GET", reference) as response:
            if response.status_code != 200:
                raise _notice_refused(f"The notice fetch returned HTTP {response.status_code}.")
            if response.url.scheme != "https":
                raise _notice_refused("The notice was redirected away from HTTPS.")
            declared = response.headers.get("content-length")
            if declared is not None and declared.isdigit() and int(declared) > NOTICE_MAX_BYTES:
                raise _notice_refused("The notice exceeds 1 MB.")
            for chunk in response.iter_bytes():
                body.extend(chunk)
                if len(body) > NOTICE_MAX_BYTES:
                    raise _notice_refused("The notice exceeds 1 MB.")
                if time.monotonic() > deadline:
                    raise _notice_refused("The notice fetch exceeded 15 s.")
            content_type = response.headers.get("content-type")
    except httpx.HTTPError as error:
        raise _notice_refused(f"The notice fetch failed ({type(error).__name__}).") from None
    if not body:
        raise _notice_refused("The notice is empty.")
    return FetchedNotice(
        source=reference,
        content=bytes(body),
        extension=_extension(content_type, urlsplit(reference).path),
        content_type=content_type,
    )


def _read_file(reference: str, source: str | None) -> FetchedNotice:
    path = Path(reference)
    try:
        if not path.is_file():
            raise _notice_refused("The notice file does not exist.")
        if path.stat().st_size > NOTICE_MAX_BYTES:
            raise _notice_refused("The notice exceeds 1 MB.")
        content = path.read_bytes()
    except OSError as error:
        raise _notice_refused(f"The notice file is unreadable ({type(error).__name__}).") from None
    if not content or len(content) > NOTICE_MAX_BYTES:
        raise _notice_refused("The notice file is empty or exceeds 1 MB.")
    label = (source or "").strip() or f"file:{path.resolve()}"
    return FetchedNotice(
        source=label, content=content, extension=_extension(None, path.name), content_type=None
    )


def fetch_notice(
    reference: str,
    *,
    source: str | None = None,
    transport: httpx.BaseTransport | None = None,
) -> FetchedNotice:
    """An HTTPS URL is fetched; anything without a URL scheme is a local file."""
    scheme = urlsplit(reference).scheme.lower()
    if scheme == "https":
        if source:
            raise _notice_refused("--notice-source applies to a notice file only.")
        return _fetch_https(reference, transport)
    if scheme:
        raise _notice_refused("A notice is an HTTPS URL or a local file.")
    return _read_file(reference, source)


# --- the database: clock, generation, the one record transaction ---------------------


@dataclass(frozen=True, slots=True)
class StoredOutcome:
    closure: GenerationClosure
    ordinal: int
    recorded_at: datetime  # this transaction's database clock
    already_recorded: bool  # an identical earlier record was returned
    recorded_count: int  # closures stored for the generation, this one included


class ClosureDatabase(Protocol):
    def clock(self) -> datetime: ...

    def resolve_generation(self, reference: str) -> uuid.UUID: ...

    def calendar(self, generation_id: uuid.UUID) -> GenerationCalendar: ...

    def record(
        self,
        generation_id: uuid.UUID,
        evidence: ClosureEvidence,
        *,
        dry_run: bool,
        before_commit: Callable[[StoredOutcome], None],
    ) -> StoredOutcome: ...

    def status(self, generation_id: uuid.UUID) -> list[dict[str, Any]]: ...


_ORDINAL_SQL = text(
    "SELECT closure_ordinal FROM paper_shadow_generation_closures "
    "WHERE generation_id = :generation_id AND session_date = :session_date"
)
_COUNT_SQL = text(
    "SELECT count(*) FROM paper_shadow_generation_closures WHERE generation_id = :generation_id"
)


class PostgresClosureDatabase:
    """Every time comes from ``SELECT now()`` on the database connection."""

    def __init__(self, factory: sessionmaker[Session]) -> None:
        self._factory = factory

    def clock(self) -> datetime:
        with self._factory() as session:
            return _utc(session.execute(text("SELECT now()")).scalar_one())

    def resolve_generation(self, reference: str) -> uuid.UUID:
        with self._factory() as session:
            if reference == "latest":
                value = session.execute(text(
                    "SELECT generation_id FROM paper_shadow_generation_manifests "
                    "ORDER BY frozen_at DESC, generation_id DESC LIMIT 1"
                )).scalar_one_or_none()
            else:
                try:
                    candidate = uuid.UUID(reference)
                except ValueError:
                    raise ClosureRefused(
                        TOOL_GENERATION_UNKNOWN, "--generation is a UUID or 'latest'."
                    ) from None
                value = session.execute(
                    text(
                        "SELECT generation_id FROM paper_shadow_generation_manifests "
                        "WHERE generation_id = :generation_id"
                    ),
                    {"generation_id": candidate},
                ).scalar_one_or_none()
        if value is None:
            raise ClosureRefused(TOOL_GENERATION_UNKNOWN, "No such registered generation.")
        return uuid.UUID(str(value))

    def calendar(self, generation_id: uuid.UUID) -> GenerationCalendar:
        with self._factory() as session:
            return load_generation_calendar(session, generation_id=generation_id)

    def record(
        self,
        generation_id: uuid.UUID,
        evidence: ClosureEvidence,
        *,
        dry_run: bool,
        before_commit: Callable[[StoredOutcome], None],
    ) -> StoredOutcome:
        with self._factory() as session:
            transaction = session.begin()
            try:
                # Transaction start on the server clock: the caller cannot set it.
                recorded_at = _utc(session.execute(text("SELECT now()")).scalar_one())
                already = any(
                    item.session_date == evidence.session_date
                    for item in load_generation_closures(session, generation_id=generation_id)
                )
                closure = record_exchange_closure(
                    session, generation_id=generation_id, evidence=evidence, now=recorded_at
                )
                keys = {"generation_id": generation_id, "session_date": closure.session_date}
                outcome = StoredOutcome(
                    closure=closure,
                    ordinal=int(session.execute(_ORDINAL_SQL, keys).scalar_one()),
                    recorded_at=recorded_at,
                    already_recorded=already,
                    recorded_count=int(session.execute(_COUNT_SQL, keys).scalar_one()),
                )
                before_commit(outcome)
            except BaseException:
                transaction.rollback()
                raise
            if dry_run:
                transaction.rollback()
            else:
                transaction.commit()
            return outcome

    def status(self, generation_id: uuid.UUID) -> list[dict[str, Any]]:
        with self._factory() as session:
            rows = session.execute(
                text(
                    "SELECT closure_ordinal, session_date, original_index, "
                    "calendar_response_sha256, notice_sha256, calendar_fetched_at, "
                    "notice_fetched_at, calendar_source, notice_source, recorded_at, "
                    "record_hash FROM paper_shadow_generation_closures "
                    "WHERE generation_id = :generation_id ORDER BY closure_ordinal"
                ),
                {"generation_id": generation_id},
            ).mappings()
            return [dict(row) for row in rows]


# --- the archive ---------------------------------------------------------------------


class ClosureArchive:
    """Files are staged before the commit and moved into place after it."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def directory(self, generation_id: uuid.UUID, day: date, *, dry_run: bool) -> Path:
        base = self.root / str(generation_id) / day.isoformat()
        return base / DRY_RUN_DIRECTORY if dry_run else base

    @staticmethod
    def stage(directory: Path, files: Mapping[str, bytes]) -> list[tuple[Path, Path]]:
        staged: list[tuple[Path, Path]] = []
        try:
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            for name, content in files.items():
                final = directory / name
                partial = directory / f".{name}.partial"
                partial.write_bytes(content)
                os.chmod(partial, 0o600)
                staged.append((partial, final))
        except OSError:
            ClosureArchive.discard(staged)
            raise
        return staged

    @staticmethod
    def publish(staged: Sequence[tuple[Path, Path]]) -> None:
        for partial, final in staged:
            os.replace(partial, final)

    @staticmethod
    def discard(staged: Sequence[tuple[Path, Path]]) -> None:
        for partial, _ in staged:
            partial.unlink(missing_ok=True)


def evidence_record(
    generation_id: uuid.UUID,
    evidence: ClosureEvidence,
    outcome: StoredOutcome,
    *,
    notice_name: str,
    dry_run: bool,
) -> dict[str, Any]:
    """``evidence.json``: the row as stored (bodies by hash; they are archived beside it)."""
    closure = outcome.closure
    return {
        "schema": ARCHIVE_SCHEMA,
        "generation_id": str(generation_id),
        "session_date": closure.session_date.isoformat(),
        "original_index": closure.original_index,
        "closure_ordinal": outcome.ordinal,
        "calendar_source": evidence.calendar_source,
        "calendar_request_start": evidence.calendar_request_start.isoformat(),
        "calendar_request_end": evidence.calendar_request_end.isoformat(),
        "calendar_http_status": evidence.calendar_http_status,
        "calendar_response_sha256": evidence.calendar_response_sha256,
        "calendar_fetched_at": _iso(evidence.calendar_fetched_at),
        "notice_source": evidence.notice_source,
        "notice_sha256": evidence.notice_sha256,
        "notice_fetched_at": _iso(evidence.notice_fetched_at),
        "recorded_at": _iso(closure.recorded_at),
        "record_hash": closure_record_hash(generation_id, closure),
        "files": {"calendar": "calendar.json", "notice": notice_name},
        "dry_run": dry_run,
        "stored": not dry_run,
    }


# --- record and status ---------------------------------------------------------------


def record_closure(
    *,
    database: ClosureDatabase,
    calendar_client: CalendarClient,
    generation: str,
    day: date,
    notice: str,
    notice_source: str | None = None,
    dry_run: bool,
    archive_root: Path = ARCHIVE_ROOT,
    notice_transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """Fetch, check, record (or roll back) and archive; the report says which.

    There is deliberately no parameter for a calendar payload, a fetch time or
    ``recorded_at``: the calendar is read live and every time is the database's.
    """
    report: dict[str, Any] = {
        "command": "record",
        "generation": generation,
        "session_date": day.isoformat(),
        "dry_run": dry_run,
        "stored": False,
        "maximum_closures": MAXIMUM_CONFIRMED_CLOSURES,
    }
    try:
        generation_id = database.resolve_generation(generation)
        report["generation_id"] = str(generation_id)
        index = database.calendar(generation_id).index_of(day)
        report["original_index"] = index
        if index is None:
            raise ClosureRefused(
                CLOSURE_NOT_FROZEN_SESSION, "Only a frozen session can be confirmed closed."
            )
        calendar = fetch_calendar(calendar_client, day)
        calendar_fetched_at = database.clock()
        report["calendar"] = {
            "source": CALENDAR_SOURCE,
            "request_start": calendar.start.isoformat(),
            "request_end": calendar.end.isoformat(),
            "http_status": calendar.http_status,
            "sha256": sha256_hex(calendar.body),
            "fetched_at": _iso(calendar_fetched_at),
        }
        fetched = fetch_notice(notice, source=notice_source, transport=notice_transport)
        notice_fetched_at = database.clock()
        report["notice"] = {
            "source": fetched.source,
            "sha256": sha256_hex(fetched.content),
            "fetched_at": _iso(notice_fetched_at),
            "content_type": fetched.content_type,
            "bytes": len(fetched.content),
        }
        require_notice_date(fetched.content, day)
        evidence = ClosureEvidence(
            session_date=day,
            calendar_source=CALENDAR_SOURCE,
            calendar_request_start=calendar.start,
            calendar_request_end=calendar.end,
            calendar_http_status=calendar.http_status,
            calendar_response=calendar.body,
            calendar_response_sha256=sha256_hex(calendar.body),
            calendar_fetched_at=calendar_fetched_at,
            notice_source=fetched.source,
            notice_content=fetched.content,
            notice_sha256=sha256_hex(fetched.content),
            notice_fetched_at=notice_fetched_at,
        )
        archive = ClosureArchive(archive_root)
        directory = archive.directory(generation_id, day, dry_run=dry_run)
        notice_name = f"notice.{fetched.extension}"
        staged: list[tuple[Path, Path]] = []

        def before_commit(outcome: StoredOutcome) -> None:
            if outcome.already_recorded and not dry_run:
                return  # the stored record is unchanged; its archive is not rewritten
            record = evidence_record(
                generation_id, evidence, outcome, notice_name=notice_name, dry_run=dry_run
            )
            try:
                staged.extend(archive.stage(directory, {
                    "calendar.json": calendar.body,
                    notice_name: fetched.content,
                    "evidence.json": (json.dumps(record, indent=1, sort_keys=True) + "\n")
                    .encode(),
                }))
            except OSError as error:
                raise ClosureRefused(
                    TOOL_ARCHIVE_FAILED,
                    f"The archive could not be written under {directory} "
                    f"({type(error).__name__}); nothing was stored.",
                ) from None

        try:
            outcome = database.record(
                generation_id, evidence, dry_run=dry_run, before_commit=before_commit
            )
        except BaseException:
            archive.discard(staged)
            raise
    except ClosureRefused as refused:
        report.update(result="REFUSED", reason_code=refused.reason_code, message=str(refused))
        return report

    closure = outcome.closure
    report.update(
        result=(
            "DRY_RUN" if dry_run else "ALREADY_RECORDED" if outcome.already_recorded
            else "RECORDED"
        ),
        validation="PASSED",
        stored=not dry_run and not outcome.already_recorded,
        already_recorded=outcome.already_recorded,
        original_index=closure.original_index,
        closure_ordinal=outcome.ordinal,
        closures_recorded=outcome.recorded_count,
        closures_remaining=MAXIMUM_CONFIRMED_CLOSURES - outcome.recorded_count,
        recorded_at=_iso(closure.recorded_at),
        record_hash=closure_record_hash(generation_id, closure),
    )
    if dry_run:
        report["note"] = (
            "Dry run: every fetch and check ran and the insert was made inside a "
            "transaction that was rolled back; nothing is stored. closure_ordinal is the "
            "ordinal a real record would receive now."
        )
    try:
        archive.publish(staged)
    except OSError as error:
        report.update(
            result="RECORDED_ARCHIVE_INCOMPLETE" if report["stored"] else "REFUSED",
            reason_code=TOOL_ARCHIVE_FAILED,
            message=(
                f"Archive move failed ({type(error).__name__}); the database row holds both "
                "bodies byte for byte."
            ),
        )
    finals = [final for _, final in staged] or (
        # An identical earlier record: show the archive it already has.
        sorted(item for item in directory.iterdir() if item.is_file()
               and not item.name.startswith("."))
        if directory.is_dir() else []
    )
    report["archive"] = {
        "directory": str(directory),
        "files": {
            final.name: {"path": str(final), "sha256": sha256_hex(final.read_bytes())}
            for final in finals if final.exists()
        },
    }
    return report


def closure_status(*, database: ClosureDatabase, generation: str,
                   archive_root: Path = ARCHIVE_ROOT) -> dict[str, Any]:
    report: dict[str, Any] = {"command": "status", "generation": generation}
    try:
        generation_id = database.resolve_generation(generation)
    except ClosureRefused as refused:
        report.update(result="REFUSED", reason_code=refused.reason_code, message=str(refused))
        return report
    rows = database.status(generation_id)
    archive = ClosureArchive(archive_root)
    closures = [
        {
            "closure_ordinal": int(row["closure_ordinal"]),
            "session_date": row["session_date"].isoformat(),
            "original_index": int(row["original_index"]),
            "calendar_response_sha256": row["calendar_response_sha256"],
            "notice_sha256": row["notice_sha256"],
            "calendar_fetched_at": _iso(row["calendar_fetched_at"]),
            "notice_fetched_at": _iso(row["notice_fetched_at"]),
            "calendar_source": row["calendar_source"],
            "notice_source": row["notice_source"],
            "recorded_at": _iso(row["recorded_at"]),
            "record_hash": row["record_hash"],
            "archive_directory": str(
                archive.directory(generation_id, row["session_date"], dry_run=False)
            ),
        }
        for row in rows
    ]
    report.update(
        result="OK",
        generation_id=str(generation_id),
        closures=closures,
        closures_recorded=len(closures),
        closures_remaining=MAXIMUM_CONFIRMED_CLOSURES - len(closures),
        maximum_closures=MAXIMUM_CONFIRMED_CLOSURES,
    )
    return report


# --- command line ----------------------------------------------------------------------


def _session_date(value: str) -> date:
    if not _ISO_DATE.match(value):
        raise argparse.ArgumentTypeError("--date is YYYY-MM-DD")
    try:
        return date.fromisoformat(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError(str(error)) from None


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(
        prog="python -m scripts.record_exchange_closure",
        description=(__doc__ or "").splitlines()[0],
    )
    commands = root.add_subparsers(dest="command", required=True)
    record = commands.add_parser("record", help="record one confirmed closure")
    record.add_argument("--generation", required=True, help="generation UUID or 'latest'")
    record.add_argument("--date", required=True, type=_session_date, dest="session_date")
    record.add_argument("--notice", required=True, help="HTTPS URL or local file of the notice")
    record.add_argument("--notice-source", default=None,
                        help="the notice's URL when --notice is a saved file")
    record.add_argument("--dry-run", action="store_true",
                        help="fetch, check and insert, then roll back; nothing is stored")
    record.add_argument("--archive-root", type=Path, default=ARCHIVE_ROOT)
    status = commands.add_parser("status", help="list recorded closures (read-only)")
    status.add_argument("--generation", required=True, help="generation UUID or 'latest'")
    status.add_argument("--archive-root", type=Path, default=ARCHIVE_ROOT)
    return root


def _emit(report: Mapping[str, Any]) -> int:
    print(json.dumps(report, indent=1, sort_keys=True, default=str))
    return 0 if report.get("result") in {"RECORDED", "ALREADY_RECORDED", "DRY_RUN", "OK"} else 1


def main(
    argv: Sequence[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
    script: Path | None = None,
    database: ClosureDatabase | None = None,
    calendar_client: CalendarClient | None = None,
    notice_transport: httpx.BaseTransport | None = None,
) -> int:
    args = parser().parse_args(argv)
    try:
        settings = Settings.from_env(os.environ if env is None else env)
    except ConfigurationError as error:
        return _emit({"command": args.command, "result": "REFUSED",
                      "reason_code": TOOL_CONFIGURATION, "message": str(error)})
    if args.command == "record":
        refusal = environment_refusal(
            settings=settings,
            cwd=Path.cwd() if cwd is None else cwd,
            script=Path(__file__) if script is None else script,
            dry_run=args.dry_run,
        )
        if refusal is not None:
            return _emit({"command": "record", "result": "REFUSED", "dry_run": False,
                          "stored": False, "reason_code": refusal.reason_code,
                          "message": str(refusal)})
    engine = None
    client: AlpacaPaperClient | None = None
    try:
        if database is None:
            engine = create_engine(settings.database_url)
            database = PostgresClosureDatabase(sessionmaker(engine))
        if args.command == "status":
            return _emit(closure_status(
                database=database, generation=args.generation, archive_root=args.archive_root
            ))
        if calendar_client is None:
            if not settings.alpaca_paper_api_key or not settings.alpaca_paper_api_secret:
                return _emit({"command": "record", "result": "REFUSED", "stored": False,
                              "reason_code": TOOL_CONFIGURATION,
                              "message": "ALPACA_PAPER_API_KEY/SECRET are required."})
            client = AlpacaPaperClient(
                settings.alpaca_paper_api_key,
                settings.alpaca_paper_api_secret,
                settings.alpaca_trading_base_url,
            )
            calendar_client = client
        return _emit(record_closure(
            database=database,
            calendar_client=calendar_client,
            generation=args.generation,
            day=args.session_date,
            notice=args.notice,
            notice_source=args.notice_source,
            dry_run=args.dry_run,
            archive_root=args.archive_root,
            notice_transport=notice_transport,
        ))
    finally:
        if client is not None:
            client.close()
        if engine is not None:
            engine.dispose()


if __name__ == "__main__":
    sys.exit(main())
