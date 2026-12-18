"""Bounded, idempotent daily-bar history backfill for Paper research replay.

Replay (``strategy.trials``) aligns up to ``MAXIMUM_REPLAY_SESSIONS`` completed
sessions across the Paper universe members plus SPY.  The planner itself only
fetches the most recent 252 sessions, so this step fills older history in small
per-cycle batches using the existing Massive daily-aggregate endpoint (one request
per symbol).  It is read-only toward brokers and never affects planning.

Idempotency: a symbol is selected only while its earliest stored VALID complete
bar is later than the target window start and no prior backfill fetch already
covered that start.  Every fetch that returns usable evidence leaves an
append-only ``HISTORY_BACKFILL_FETCHED`` audit marker, so provider-side
shortfalls (e.g. symbols listed after the window start) are not re-requested.
Transient failures leave a per-session ``HISTORY_BACKFILL_FAILED`` marker and
are retried once the next completed session appears.

Forward refresh: benchmark ETFs are kept current, and so is every symbol Paper
has traded (Champion Paper fills): through the last completed session while the
position is open, and through its last fill session once it is closed. The
planner only fetches bars for the day's universe, so without this a held symbol
that leaves the universe stops getting bars and the scorecard cannot mark it.
Universe members (latest Paper universe release plus the configured core) are
kept current too: normally the Champion cut already stored them, so nothing is
fetched, but while the strategy is frozen there is no cut and this is their
only daily bar source.
These bars are stored only; the planner universe and its inputs are unchanged.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, Protocol

from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from swing_trading_assistant.ingestion import (
    MarketSession,
    NormalizedDailyBar,
    normalize_market_calendar,
    normalize_massive_daily_bars,
)
from swing_trading_assistant.ingestion.daily_bars import massive_bar_stamp
from swing_trading_assistant.providers import MassiveDailyBarsResponse
from swing_trading_assistant.strategy.trials import MAXIMUM_REPLAY_SESSIONS

_LOGGER = logging.getLogger(__name__)

TARGET_SESSIONS = MAXIMUM_REPLAY_SESSIONS
DEFAULT_SYMBOLS_PER_CYCLE = 15
DEFAULT_MAX_SECONDS = 180.0
# 756 sessions is ~3 calendar years; leave slack for holidays.
_CALENDAR_LOOKBACK = timedelta(days=1150)
_BAR_CLOSE_DELAY = timedelta(minutes=20)
_PRE_OPEN_GUARD = timedelta(minutes=60)
_PROVIDER = "massive"
_ADJUSTMENT_BASIS = "split-adjusted-dividend-unadjusted"
# Benchmark ETFs for the T3c scorecard (SPY/QQQ are also planner sensors). They
# are backfilled like universe symbols and additionally kept current forward.
BENCHMARK_SYMBOLS = ("SPY", "QQQ", "IEF", "AGG", "BIL")
_ENTRY_PURPOSE = "ENTRY"
# Same fill scope and purposes as the scorecard sleeve (scorecard_core_satellite).
_EXIT_PURPOSES = ("ENSURE_PROTECTIVE_STOP", "EXIT_SUBMIT_MARKET_SELL",
                  "EXIT_SUBMIT_STOP_SELL", "EXIT_REPLACE_STOP_SELL")
FETCHED_ACTION = "HISTORY_BACKFILL_FETCHED"
FAILED_ACTION = "HISTORY_BACKFILL_FAILED"


@dataclass(frozen=True, slots=True)
class HistoryBackfillConfig:
    symbols_per_cycle: int = DEFAULT_SYMBOLS_PER_CYCLE
    max_seconds: float = DEFAULT_MAX_SECONDS
    target_sessions: int = TARGET_SESSIONS

    @property
    def enabled(self) -> bool:
        return self.symbols_per_cycle > 0

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> HistoryBackfillConfig:
        def _number(name: str, default: float) -> float:
            raw = env.get(name)
            if raw is None or not raw.strip():
                return default
            try:
                value = float(raw)
            except ValueError:
                _LOGGER.error("Ignoring invalid %s; using default.", name)
                return default
            return value if value >= 0 else default

        return cls(
            symbols_per_cycle=int(
                _number("HISTORY_BACKFILL_SYMBOLS_PER_CYCLE", DEFAULT_SYMBOLS_PER_CYCLE)
            ),
            max_seconds=_number("HISTORY_BACKFILL_MAX_SECONDS", DEFAULT_MAX_SECONDS),
        )


@dataclass(frozen=True, slots=True)
class HistoryBackfillResult:
    status: str
    symbols_attempted: int = 0
    bars_inserted: int = 0
    shortfalls: tuple[str, ...] = ()
    failures: tuple[str, ...] = ()
    remaining: int = 0
    window_start: str | None = None
    window_end: str | None = None
    # W-47 Part B (18.2): the pending-outcome part of the forward refresh. The refresh
    # "ran to its end" only when every pending target was attempted (none skipped by the
    # deadline); a per-symbol failure is counted, not a failure of the pass.
    pending_targets: int = 0
    pending_failed: int = 0
    pending_skipped: int = 0
    refresh_completed: bool = False


@dataclass(frozen=True, slots=True)
class BackfillCandidate:
    symbol: str
    earliest_stored: date | None
    exhausted: bool
    failed_for_window_end: bool


@dataclass(frozen=True, slots=True)
class PendingOutcomeTarget:
    """W-47 Part B (B-4, Q12): bars a setup-qualified candidate still needs.

    ``through`` is the 10th session after the signal, capped at the last completed
    session; ``gaps`` are missing intermediate sessions before the symbol's latest stored
    bar, which the forward refresh (after the latest stored bar) would never fetch.
    """

    through: date
    gaps: tuple[date, ...] = ()


@dataclass(frozen=True, slots=True)
class BackfillStoreOutcome:
    bars_inserted: int
    conflict_session: str | None = None


class CalendarSource(Protocol):
    def calendar(self, start: date, end: date) -> list[dict[str, Any]]: ...


class DailyBarsSource(Protocol):
    def daily_bars_response(
        self, symbol: str, start: date, end: date
    ) -> MassiveDailyBarsResponse: ...


class HistoryBackfillRepository(Protocol):
    def universe_symbols(self) -> tuple[str, ...]: ...

    def candidates(
        self, *, symbols: Sequence[str], window_start: date, window_end: date
    ) -> tuple[BackfillCandidate, ...]: ...

    def ensure_instruments(self, *, symbols: Sequence[str], recorded_at: datetime) -> None: ...

    def latest_stored(
        self, *, symbols: Sequence[str], window_end: date
    ) -> Mapping[str, date | None]: ...

    def traded_symbol_targets(
        self, *, window_start: date, window_end: date
    ) -> Mapping[str, date]: ...

    def pending_outcome_targets(
        self, *, window_start: date, window_end: date
    ) -> Mapping[str, PendingOutcomeTarget]: ...

    def store(
        self,
        *,
        symbol: str,
        sessions: tuple[MarketSession, ...],
        bars: tuple[NormalizedDailyBar, ...],
        provider_response: MassiveDailyBarsResponse,
        requested_start: date,
        requested_end: date,
        recorded_at: datetime,
    ) -> BackfillStoreOutcome: ...

    def record_fetch(
        self,
        *,
        symbol: str,
        requested_start: date,
        requested_end: date,
        first_stored: date | None,
        shortfall_sessions: int,
        status: str,
        recorded_at: datetime,
    ) -> None: ...

    def record_failure(
        self, *, symbol: str, window_end: date, reason: str, recorded_at: datetime
    ) -> None: ...


def backfill_window(
    calendar_rows: list[dict[str, Any]], now: datetime, *, target_sessions: int
) -> tuple[tuple[MarketSession, ...], bool]:
    """Return the last ``target_sessions`` completed sessions and a market-hours flag."""
    calendar = normalize_market_calendar(calendar_rows)
    in_market_hours = any(
        session.open_at - _PRE_OPEN_GUARD <= now <= session.close_at + _BAR_CLOSE_DELAY
        for session in calendar
    )
    completed = tuple(
        session for session in calendar if now >= session.close_at + _BAR_CLOSE_DELAY
    )
    return completed[-target_sessions:], in_market_hours


def contiguous_tail(
    response: MassiveDailyBarsResponse, expected: tuple[MarketSession, ...]
) -> tuple[MarketSession, ...]:
    """Longest suffix of ``expected`` that the provider response fully covers.

    Tolerates listing dates after the window start (and provider holes) by
    anchoring on the newest requested session, which adjoins stored history.
    """
    present: set[date] = set()
    for raw in response.results:
        try:
            # Same session rule as normalize_massive_daily_bars.
            present.add(massive_bar_stamp(raw["t"]).session_date)
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
    index = len(expected)
    while index > 0 and expected[index - 1].session_date in present:
        index -= 1
    return expected[index:]


def run_history_backfill(
    *,
    calendar_source: CalendarSource,
    massive_factory: Callable[[], DailyBarsSource],
    repository: HistoryBackfillRepository,
    now: datetime,
    config: HistoryBackfillConfig,
    extra_symbols: Sequence[str] = (),
    monotonic: Callable[[], float] = time.monotonic,
) -> HistoryBackfillResult:
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware.")
    if not config.enabled:
        return HistoryBackfillResult(status="DISABLED")
    started = monotonic()
    window, in_market_hours = backfill_window(
        calendar_source.calendar((now - _CALENDAR_LOOKBACK).date(), now.date()),
        now,
        target_sessions=config.target_sessions,
    )
    if in_market_hours:
        return HistoryBackfillResult(status="SKIPPED_MARKET_HOURS")
    if not window:
        return HistoryBackfillResult(status="NO_CALENDAR")
    window_start = window[0].session_date
    window_end = window[-1].session_date
    repository.ensure_instruments(symbols=BENCHMARK_SYMBOLS, recorded_at=now)
    symbols = tuple(
        dict.fromkeys(
            symbol.strip().upper()
            for symbol in (
                *repository.universe_symbols(), "SPY", *extra_symbols, *BENCHMARK_SYMBOLS
            )
            if symbol and symbol.strip()
        )
    )
    candidates = tuple(
        candidate
        for candidate in repository.candidates(
            symbols=symbols, window_start=window_start, window_end=window_end
        )
        if not candidate.exhausted
        and (candidate.earliest_stored is None or candidate.earliest_stored > window_start)
    )
    eligible = sorted(
        (candidate for candidate in candidates if not candidate.failed_for_window_end),
        key=lambda candidate: candidate.symbol,
    )
    batch = eligible[: config.symbols_per_cycle]
    attempted = inserted = completed = 0
    shortfalls: list[str] = []
    failures: list[str] = []
    massive: DailyBarsSource | None = None
    for candidate in batch:
        if monotonic() - started > config.max_seconds:
            break
        attempted += 1
        symbol = candidate.symbol
        expected = tuple(
            session
            for session in window
            if candidate.earliest_stored is None
            or session.session_date < candidate.earliest_stored
        )
        if not expected:
            completed += 1
            continue
        requested_start = expected[0].session_date
        requested_end = expected[-1].session_date
        try:
            if massive is None:
                massive = massive_factory()
            response = massive.daily_bars_response(symbol, requested_start, requested_end)
            tail = contiguous_tail(response, expected)
            bars = (
                normalize_massive_daily_bars(response, expected_sessions=tail, ingested_at=now)
                if tail
                else ()
            )
            status = "COMPLETE"
            if bars:
                outcome = repository.store(
                    symbol=symbol,
                    sessions=tail,
                    bars=bars,
                    provider_response=response,
                    requested_start=requested_start,
                    requested_end=requested_end,
                    recorded_at=now,
                )
                if outcome.conflict_session is not None:
                    status = "CONFLICT"
                    tail = ()
                else:
                    inserted += outcome.bars_inserted
            shortfall = len(expected) - len(tail)
            if shortfall:
                status = "SHORTFALL" if status == "COMPLETE" else status
                shortfalls.append(f"{symbol}:{shortfall}")
            repository.record_fetch(
                symbol=symbol,
                requested_start=requested_start,
                requested_end=requested_end,
                first_stored=tail[0].session_date if tail else None,
                shortfall_sessions=shortfall,
                status=status,
                recorded_at=now,
            )
            completed += 1
        except Exception as error:  # one symbol must never abort the batch
            failures.append(symbol)
            _LOGGER.warning(
                "History backfill failed for %s: %s", symbol, type(error).__name__
            )
            try:
                repository.record_failure(
                    symbol=symbol,
                    window_end=window_end,
                    reason=type(error).__name__,
                    recorded_at=now,
                )
            except Exception:
                _LOGGER.error("History backfill failure marker could not be recorded.")
    def _source() -> DailyBarsSource:
        nonlocal massive
        if massive is None:
            massive = massive_factory()
        return massive

    pending, pending_readable = _pending_targets(repository, window)
    targets = _forward_targets(repository, window, universe=symbols, pending=pending)
    deadline = started + config.max_seconds
    gap_inserted, gap_failures = _fill_pending_gaps(
        repository=repository, massive_factory=_source, pending=pending, window=window,
        now=now, deadline=deadline, monotonic=monotonic,
    )
    inserted += gap_inserted
    failures.extend(gap_failures)
    forward = _forward_refresh(
        repository=repository, massive_factory=_source, targets=targets,
        window=window, now=now, deadline=deadline, monotonic=monotonic,
    )
    inserted += forward.inserted
    failures.extend(forward.failures)
    pending_failed = sum(
        1 for symbol in pending
        if f"pending_outcome:{symbol}" in forward.failures
        or f"pending_outcome_gap:{symbol}" in gap_failures
        or (symbol in forward.failed_symbols)
    )
    return HistoryBackfillResult(
        status="COMPLETE" if len(candidates) == completed else "PARTIAL",
        symbols_attempted=attempted,
        bars_inserted=inserted,
        shortfalls=tuple(shortfalls),
        failures=tuple(failures),
        remaining=len(candidates) - completed,
        window_start=window_start.isoformat(),
        window_end=window_end.isoformat(),
        pending_targets=len(pending),
        pending_failed=pending_failed,
        pending_skipped=sum(1 for symbol in pending if symbol in forward.skipped),
        refresh_completed=pending_readable and not any(
            symbol in forward.skipped for symbol in pending
        ),
    )


def _pending_targets(
    repository: HistoryBackfillRepository, window: tuple[MarketSession, ...],
) -> tuple[Mapping[str, PendingOutcomeTarget], bool]:
    """(targets, readable). An unreadable target list means the refresh cannot have
    attempted every pending target, so no maturation pass may follow it (18.2)."""
    reader = getattr(repository, "pending_outcome_targets", None)
    if reader is None:
        return {}, True
    try:
        return dict(reader(
            window_start=window[0].session_date, window_end=window[-1].session_date,
        )), True
    except Exception as error:  # informational bars must never abort the hook
        _LOGGER.warning("Pending-outcome bar targets unavailable: %s", type(error).__name__)
        return {}, False


def _fill_pending_gaps(
    *,
    repository: HistoryBackfillRepository,
    massive_factory: Callable[[], DailyBarsSource],
    pending: Mapping[str, PendingOutcomeTarget],
    window: tuple[MarketSession, ...],
    now: datetime,
    deadline: float,
    monotonic: Callable[[], float],
) -> tuple[int, list[str]]:
    """Bounded backward request for missing intermediate sessions only (Q12).

    Stored bars are never overwritten: the existing ``store`` path keeps the first
    version and records any different payload as a revision.
    """
    by_date = {session.session_date: session for session in window}
    inserted = 0
    failures: list[str] = []
    for symbol in sorted(pending):
        gaps = tuple(by_date[day] for day in pending[symbol].gaps if day in by_date)
        if not gaps or monotonic() > deadline:
            continue
        try:
            response = massive_factory().daily_bars_response(
                symbol, gaps[0].session_date, gaps[-1].session_date
            )
            present: set[date] = set()
            for raw in response.results:
                try:
                    present.add(massive_bar_stamp(raw["t"]).session_date)
                except (KeyError, TypeError, ValueError, OverflowError):
                    continue
            expected = tuple(session for session in gaps if session.session_date in present)
            if not expected:
                continue
            bars = normalize_massive_daily_bars(
                response, expected_sessions=expected, ingested_at=now
            )
            outcome = repository.store(
                symbol=symbol, sessions=expected, bars=bars, provider_response=response,
                requested_start=gaps[0].session_date, requested_end=gaps[-1].session_date,
                recorded_at=now,
            )
            if outcome.conflict_session is None:
                inserted += outcome.bars_inserted
        except Exception as error:  # one symbol must never abort the planner hook
            failures.append(f"pending_outcome_gap:{symbol}")
            _LOGGER.warning("Pending gap bars failed for %s: %s", symbol, type(error).__name__)
    return inserted, failures


def _forward_targets(
    repository: HistoryBackfillRepository, window: tuple[MarketSession, ...],
    *, universe: Sequence[str] = (),
    pending: Mapping[str, PendingOutcomeTarget] | None = None,
) -> dict[str, tuple[str, date]]:
    """Symbol -> (failure label, last session that must be stored).

    Benchmarks first (unchanged behaviour); then traded symbols in name order;
    then universe members, always through the window end. A failed traded-symbol
    read only drops those targets for this cycle.

    W-47 Part B (Q12): pending-outcome targets merge on the **latest** required
    session; a pending target never shortens a benchmark, traded or universe target,
    and none of those shortens a pending one.
    """
    window_end = window[-1].session_date
    targets = {symbol: ("benchmark", window_end) for symbol in BENCHMARK_SYMBOLS}
    try:
        traded = repository.traded_symbol_targets(
            window_start=window[0].session_date, window_end=window_end
        )
    except Exception as error:  # informational bars must never abort the hook
        _LOGGER.warning("Traded-symbol bar targets unavailable: %s", type(error).__name__)
        traded = {}
    for symbol in sorted(traded):
        if symbol not in targets:
            targets[symbol] = ("traded", min(traded[symbol], window_end))
    for symbol, target in sorted((pending or {}).items()):
        through = min(target.through, window_end)
        label, existing = targets.get(symbol, ("pending_outcome", through))
        targets[symbol] = (label, max(existing, through))
    for symbol in universe:
        label, _through = targets.get(symbol, ("universe", window_end))
        targets[symbol] = (label, window_end)
    return targets


@dataclass(frozen=True, slots=True)
class ForwardRefreshResult:
    inserted: int
    failures: list[str]
    # Targets never attempted because the deadline had passed (18.2: blocks the pass).
    skipped: frozenset[str] = frozenset()
    failed_symbols: frozenset[str] = frozenset()


def _forward_refresh(
    *,
    repository: HistoryBackfillRepository,
    massive_factory: Callable[[], DailyBarsSource],
    targets: Mapping[str, tuple[str, date]],
    window: tuple[MarketSession, ...],
    now: datetime,
    deadline: float,
    monotonic: Callable[[], float],
) -> ForwardRefreshResult:
    """Fetch completed sessions after each symbol's latest stored bar, up to its target.

    A symbol without any stored bar is left to the backward backfill above. A target
    reached after the deadline is reported as skipped, never silently dropped (GPT's
    deadline-skip finding, 18.9).
    """
    inserted = 0
    failures: list[str] = []
    skipped: set[str] = set()
    failed_symbols: set[str] = set()
    latest = repository.latest_stored(symbols=tuple(targets), window_end=window[-1].session_date)
    for symbol, (label, through) in targets.items():
        last = latest.get(symbol)
        if last is None:
            continue
        if monotonic() > deadline:
            skipped.add(symbol)
            continue
        expected = tuple(
            session for session in window if last < session.session_date <= through
        )
        if not expected:
            continue
        try:
            response = massive_factory().daily_bars_response(
                symbol, expected[0].session_date, expected[-1].session_date
            )
            tail = contiguous_tail(response, expected)
            if not tail:
                continue
            bars = normalize_massive_daily_bars(response, expected_sessions=tail, ingested_at=now)
            outcome = repository.store(
                symbol=symbol, sessions=tail, bars=bars, provider_response=response,
                requested_start=expected[0].session_date,
                requested_end=expected[-1].session_date, recorded_at=now,
            )
            if outcome.conflict_session is None:
                inserted += outcome.bars_inserted
        except Exception as error:  # one symbol must never abort the planner hook
            failures.append(f"{label}:{symbol}")
            failed_symbols.add(symbol)
            _LOGGER.warning("Forward bars failed for %s: %s", symbol, type(error).__name__)
    return ForwardRefreshResult(inserted, failures, frozenset(skipped), frozenset(failed_symbols))


class HistoryBackfillRunner:
    """Planner hook: never raises, always logs one summary line."""

    def __init__(
        self,
        *,
        repository_factory: Callable[[], HistoryBackfillRepository],
        config: HistoryBackfillConfig,
    ) -> None:
        self._repository_factory = repository_factory
        self._config = config

    def run(
        self,
        *,
        calendar_source: CalendarSource,
        massive: DailyBarsSource | None,
        massive_builder: Callable[[], Any],
        now: datetime,
        extra_symbols: Sequence[str] = (),
    ) -> HistoryBackfillResult:
        if not self._config.enabled:
            return HistoryBackfillResult(status="DISABLED")
        built: list[Any] = []

        def _massive() -> DailyBarsSource:
            if massive is not None:
                return massive
            client = massive_builder()
            built.append(client)
            return client  # type: ignore[no-any-return]

        try:
            result = run_history_backfill(
                calendar_source=calendar_source,
                massive_factory=_massive,
                repository=self._repository_factory(),
                now=now,
                config=self._config,
                extra_symbols=extra_symbols,
            )
        except Exception as error:
            _LOGGER.error("History backfill cycle failed: %s", type(error).__name__)
            result = HistoryBackfillResult(status="FAILED", failures=(type(error).__name__,))
        finally:
            for client in built:
                try:
                    client.close()
                except Exception:
                    _LOGGER.error("History backfill Massive client close failed.")
        _LOGGER.info("history_backfill %s", asdict(result))
        return result


TRADED_SYMBOL_TARGETS_SQL = """
SELECT instrument.symbol,
       MAX(CAST(timezone('America/New_York', fill.executed_at) AS date)) AS last_fill_session,
       SUM(CASE WHEN intent.purpose = :entry THEN fill.quantity ELSE -fill.quantity END)
         AS net_quantity
FROM paper_fill_observations fill
JOIN order_intents intent ON intent.id = fill.order_intent_id
JOIN trade_plans plan ON plan.id = intent.trade_plan_id
JOIN signals signal ON signal.id = plan.signal_id
JOIN instruments instrument ON instrument.id = signal.instrument_id
WHERE plan.portfolio = 'CHAMPION_PAPER' AND fill.broker = 'ALPACA_PAPER'
  AND intent.purpose = ANY(CAST(:purposes AS text[]))
GROUP BY instrument.symbol
HAVING MAX(CAST(timezone('America/New_York', fill.executed_at) AS date)) >= :window_start
ORDER BY instrument.symbol
"""


PENDING_OUTCOME_TARGETS_SQL = """
WITH pending AS (
  SELECT evaluation.id, evaluation.instrument_id, evaluation.signal_session
  FROM strategy_evaluations evaluation
  WHERE evaluation.status = ANY(:statuses)
    AND evaluation.signal_session BETWEEN :start AND :window_end
    AND (SELECT count(*) FROM (
           SELECT horizon_sessions FROM shadow_candidate_outcomes
           WHERE evaluation_id = evaluation.id
           UNION
           SELECT horizon_sessions FROM shadow_candidate_outcome_states
           WHERE evaluation_id = evaluation.id) AS covered) < 4
)
SELECT instrument.symbol,
       (SELECT market.session_date FROM market_sessions market
        WHERE market.session_date > pending.signal_session
        ORDER BY market.session_date OFFSET 9 LIMIT 1) AS tenth_session,
       ARRAY(
         SELECT market.session_date FROM market_sessions market
         WHERE market.session_date > pending.signal_session
           AND market.session_date <= :window_end
           AND market.session_date < (
             SELECT max(bar.session_date) FROM daily_bars bar
             WHERE bar.instrument_id = pending.instrument_id
               AND bar.provider = :provider AND bar.adjustment_basis = :basis
               AND bar.quality_status = 'VALID' AND bar.is_complete = true)
           AND NOT EXISTS (
             SELECT 1 FROM daily_bars bar
             WHERE bar.instrument_id = pending.instrument_id
               AND bar.session_date = market.session_date
               AND bar.provider = :provider AND bar.adjustment_basis = :basis
               AND bar.quality_status = 'VALID' AND bar.is_complete = true)
         ORDER BY market.session_date LIMIT 10
       ) AS gaps
FROM pending
JOIN instruments instrument ON instrument.id = pending.instrument_id
ORDER BY instrument.symbol, pending.signal_session
"""


def _snapshot_members(snapshot: object) -> list[str]:
    if not isinstance(snapshot, dict):
        return []
    symbols: list[str] = []
    core = snapshot.get("core_symbols")
    if isinstance(core, list):
        symbols.extend(str(symbol) for symbol in core if isinstance(symbol, str))
    dynamic = snapshot.get("dynamic_members")
    if isinstance(dynamic, list):
        symbols.extend(
            str(member["symbol"])
            for member in dynamic
            if isinstance(member, dict) and isinstance(member.get("symbol"), str)
        )
    return symbols


class _StoreConflict(Exception):
    def __init__(self, session_date: str) -> None:
        super().__init__(session_date)
        self.session_date = session_date


class PostgresHistoryBackfillRepository:
    def __init__(self, factory: sessionmaker[Session]) -> None:
        self._factory = factory

    def universe_symbols(self) -> tuple[str, ...]:
        """Members whose bars are kept current. Chooses bars only; grants nothing.

        The latest publication release, as before. W-47 Part B (19.3 readers): plus the
        latest evidence release of the active identity (the latest activation row's) and
        of each identity an open generation registers as its source.
        """
        with self._factory() as session:
            row = session.execute(
                text(
                    """
                    SELECT selection_snapshot FROM paper_universe_releases
                    WHERE paper_authority = true AND live_authority = false
                    ORDER BY signal_session DESC, created_at DESC, id DESC
                    LIMIT 1
                    """
                )
            ).scalar_one_or_none()
        snapshots = [row, *self._evidence_member_snapshots()]
        symbols: list[str] = []
        for snapshot in snapshots:
            symbols.extend(_snapshot_members(snapshot))
        return tuple(dict.fromkeys(symbols))

    def _evidence_member_snapshots(self) -> Sequence[object]:
        """Part B only (from its switch on), in its own session: an error here never
        aborts the publication read or the rest of the backfill (fix round 1, item 4)."""
        from swing_trading_assistant.evaluation_only import evaluation_only_effective
        from swing_trading_assistant.shadow_outcome_states import new_york_date

        if not evaluation_only_effective(new_york_date(datetime.now(UTC))):
            return ()
        try:
            with self._factory() as session:
                return self._evidence_snapshots(session)
        except Exception as error:  # chooses bars only: never abort the hook
            _LOGGER.warning("Evidence release members unavailable: %s", type(error).__name__)
            return ()

    @staticmethod
    def _evidence_snapshots(session: Session) -> Sequence[object]:
        from swing_trading_assistant.strategy.shadow_generation_store import (
            load_open_generation_programs,
        )

        identities: set[tuple[str, str, str]] = set()
        active = session.execute(text("""
            SELECT strategy.strategy_id, strategy.version, strategy.parameter_hash
            FROM paper_strategy_activation_events latest
            JOIN strategy_versions strategy ON strategy.id = latest.strategy_version_id
            ORDER BY latest.occurred_at DESC, latest.id DESC LIMIT 1
        """)).one_or_none()
        if active is not None:
            identities.add((str(active[0]), str(active[1]), str(active[2])))
        programs = load_open_generation_programs(session)
        for program in programs:
            identities.add(
                (program.strategy_id, program.base_strategy_version, program.base_parameter_hash)
            )
        snapshots: list[object] = []
        for strategy_id, version, parameter_hash in sorted(identities):
            snapshots.extend(session.execute(text("""
                SELECT selection_snapshot FROM paper_research_universe_evidence
                WHERE strategy_id = :strategy_id AND strategy_version = :version
                  AND parameter_hash = :parameter_hash
                ORDER BY signal_session DESC, created_at DESC, id DESC
                LIMIT 1
            """), {"strategy_id": strategy_id, "version": version,
                   "parameter_hash": parameter_hash}).scalars().all())
        return snapshots

    def pending_outcome_targets(
        self, *, window_start: date, window_end: date
    ) -> Mapping[str, PendingOutcomeTarget]:
        """W-47 Part B (B-4, Q12): setup-qualified candidates still lacking a state.

        Only Part B signal sessions (on or after the switch); REJECTED evaluations are
        never targets. The target is the 10th market session after the signal, capped at
        ``window_end``; gaps are stored-calendar sessions after the signal and before the
        symbol's latest stored bar that have no stored bar.
        """
        from swing_trading_assistant.evaluation_only import (
            EVALUATION_ONLY_EFFECTIVE_SESSION,
            SETUP_QUALIFIED_STATUSES,
        )

        start = max(window_start, EVALUATION_ONLY_EFFECTIVE_SESSION)
        with self._factory() as session:
            rows = session.execute(text(PENDING_OUTCOME_TARGETS_SQL), {
                "statuses": list(SETUP_QUALIFIED_STATUSES), "start": start,
                "window_end": window_end, "provider": _PROVIDER, "basis": _ADJUSTMENT_BASIS,
            }).mappings().all()
        targets: dict[str, PendingOutcomeTarget] = {}
        for row in rows:
            symbol = str(row["symbol"])
            through = min(row["tenth_session"] or window_end, window_end)
            gaps = tuple(sorted(row["gaps"] or ()))
            current = targets.get(symbol)
            if current is not None:
                through = max(through, current.through)
                gaps = tuple(sorted(set(gaps) | set(current.gaps)))
            targets[symbol] = PendingOutcomeTarget(through=through, gaps=gaps)
        return targets

    def ensure_instruments(self, *, symbols: Sequence[str], recorded_at: datetime) -> None:
        with self._factory.begin() as session:
            for symbol in symbols:
                session.execute(
                    text(
                        """
                        INSERT INTO instruments
                          (id, symbol, asset_type, exchange, currency, is_active, created_at)
                        VALUES (:id, :symbol, 'BENCHMARK_ETF', 'US', 'USD', true, :created_at)
                        ON CONFLICT (symbol) DO NOTHING
                        """
                    ),
                    {"id": uuid.uuid4(), "symbol": symbol, "created_at": recorded_at},
                )

    def latest_stored(
        self, *, symbols: Sequence[str], window_end: date
    ) -> Mapping[str, date | None]:
        with self._factory() as session:
            rows = session.execute(
                text(
                    """
                    SELECT instrument.symbol, MAX(bar.session_date) AS latest
                    FROM instruments instrument
                    LEFT JOIN daily_bars bar ON bar.instrument_id = instrument.id
                      AND bar.provider = :provider AND bar.adjustment_basis = :basis
                      AND bar.quality_status = 'VALID' AND bar.is_complete = true
                      AND bar.session_date <= :window_end
                    WHERE instrument.symbol = ANY(CAST(:symbols AS text[]))
                    GROUP BY instrument.symbol
                    """
                ),
                {"provider": _PROVIDER, "basis": _ADJUSTMENT_BASIS,
                 "window_end": window_end, "symbols": list(symbols)},
            ).mappings().all()
        return {str(row["symbol"]): row["latest"] for row in rows}

    def traded_symbol_targets(
        self, *, window_start: date, window_end: date
    ) -> Mapping[str, date]:
        """Champion Paper symbols with a fill on or after ``window_start``.

        Open (net filled quantity > 0): ``window_end``; closed: last fill session.
        """
        with self._factory() as session:
            rows = session.execute(text(TRADED_SYMBOL_TARGETS_SQL), {
                "window_start": window_start, "entry": _ENTRY_PURPOSE,
                "purposes": [_ENTRY_PURPOSE, *_EXIT_PURPOSES],
            }).mappings().all()
        return {
            str(row["symbol"]): (
                window_end if row["net_quantity"] > 0 else row["last_fill_session"]
            )
            for row in rows
        }

    def candidates(
        self, *, symbols: Sequence[str], window_start: date, window_end: date
    ) -> tuple[BackfillCandidate, ...]:
        with self._factory() as session:
            rows = session.execute(
                text(
                    """
                    SELECT instrument.symbol,
                      (SELECT MIN(bar.session_date) FROM daily_bars bar
                        WHERE bar.instrument_id = instrument.id
                          AND bar.provider = :provider
                          AND bar.adjustment_basis = :basis
                          AND bar.quality_status = 'VALID'
                          AND bar.is_complete = true
                          AND bar.session_date <= :window_end) AS earliest_stored,
                      EXISTS (SELECT 1 FROM audit_events event
                        WHERE event.entity_type = 'instrument'
                          AND event.entity_id = instrument.id
                          AND event.action = :fetched
                          AND CAST(event.event_data->>'requested_start' AS date)
                              <= :window_start) AS exhausted,
                      EXISTS (SELECT 1 FROM audit_events event
                        WHERE event.entity_type = 'instrument'
                          AND event.entity_id = instrument.id
                          AND event.action = :failed
                          AND event.event_data->>'window_end' = :window_end_text)
                        AS failed_for_window_end
                    FROM instruments instrument
                    WHERE instrument.symbol = ANY(CAST(:symbols AS text[]))
                    ORDER BY instrument.symbol
                    """
                ),
                {
                    "provider": _PROVIDER,
                    "basis": _ADJUSTMENT_BASIS,
                    "window_start": window_start,
                    "window_end": window_end,
                    "window_end_text": window_end.isoformat(),
                    "fetched": FETCHED_ACTION,
                    "failed": FAILED_ACTION,
                    "symbols": list(symbols),
                },
            ).mappings().all()
        return tuple(
            BackfillCandidate(
                symbol=str(row["symbol"]),
                earliest_stored=row["earliest_stored"],
                exhausted=bool(row["exhausted"]),
                failed_for_window_end=bool(row["failed_for_window_end"]),
            )
            for row in rows
        )

    def store(
        self,
        *,
        symbol: str,
        sessions: tuple[MarketSession, ...],
        bars: tuple[NormalizedDailyBar, ...],
        provider_response: MassiveDailyBarsResponse,
        requested_start: date,
        requested_end: date,
        recorded_at: datetime,
    ) -> BackfillStoreOutcome:
        from swing_trading_assistant.persistence.champion import (
            _audit_bar_revisions,
            _hash_json,
            _id,
            _json,
            _store_bars,
            _store_sessions,
        )

        if not bars:
            raise ValueError("At least one normalized bar is required.")
        now = recorded_at.astimezone(UTC)
        envelope = {
            "request": {
                "symbol": symbol,
                "start": requested_start.isoformat(),
                "end": requested_end.isoformat(),
                "adjusted": True,
                "purpose": "history-backfill",
            },
            "response": provider_response.raw_payload,
        }
        payload_hash = _hash_json(envelope)
        payload_id = _id(f"raw:massive:{payload_hash}")
        session = self._factory()
        try:
            with session.begin():
                instrument_id: uuid.UUID = session.execute(
                    text("SELECT id FROM instruments WHERE symbol = :symbol"),
                    {"symbol": symbol},
                ).scalar_one()
                _store_sessions(session, sessions, now)
                session.execute(
                    text(
                        """
                        INSERT INTO raw_provider_payloads
                          (id, provider, endpoint, content_hash, retrieved_at, payload)
                        VALUES (:id, 'massive', '/v2/aggs/ticker', :content_hash,
                                :retrieved_at, CAST(:payload AS jsonb))
                        ON CONFLICT (provider, content_hash) DO NOTHING
                        """
                    ),
                    {
                        "id": payload_id,
                        "content_hash": payload_hash,
                        "retrieved_at": now,
                        "payload": _json(envelope),
                    },
                )
                before = self._count(session, instrument_id, bars)
                result = _store_bars(session, instrument_id, payload_id, bars)
                if result.conflict_session is not None:
                    # Roll back the whole symbol; conflicting facts are never merged.
                    raise _StoreConflict(result.conflict_session)
                _audit_bar_revisions(
                    session,
                    symbol=symbol,
                    instrument_id=instrument_id,
                    sessions=result.revised_sessions,
                    occurred_at=now,
                )
                inserted = self._count(session, instrument_id, bars) - before
        except _StoreConflict as conflict:
            return BackfillStoreOutcome(0, conflict_session=conflict.session_date)
        finally:
            session.close()
        return BackfillStoreOutcome(inserted)

    @staticmethod
    def _count(session: Session, instrument_id: Any, bars: tuple[NormalizedDailyBar, ...]) -> int:
        return int(
            session.execute(
                text(
                    """
                    SELECT count(*) FROM daily_bars
                    WHERE instrument_id = :instrument_id
                      AND provider = :provider AND adjustment_basis = :basis
                      AND session_date BETWEEN :start AND :end
                    """
                ),
                {
                    "instrument_id": instrument_id,
                    "provider": _PROVIDER,
                    "basis": _ADJUSTMENT_BASIS,
                    "start": bars[0].bar.session,
                    "end": bars[-1].bar.session,
                },
            ).scalar_one()
        )

    def record_fetch(
        self,
        *,
        symbol: str,
        requested_start: date,
        requested_end: date,
        first_stored: date | None,
        shortfall_sessions: int,
        status: str,
        recorded_at: datetime,
    ) -> None:
        self._audit(
            symbol=symbol,
            action=FETCHED_ACTION,
            key=f"history-backfill:{symbol}:{requested_start}:{requested_end}",
            data={
                "symbol": symbol,
                "requested_start": requested_start.isoformat(),
                "requested_end": requested_end.isoformat(),
                "first_stored": None if first_stored is None else first_stored.isoformat(),
                "shortfall_sessions": shortfall_sessions,
                "status": status,
            },
            recorded_at=recorded_at,
        )

    def record_failure(
        self, *, symbol: str, window_end: date, reason: str, recorded_at: datetime
    ) -> None:
        self._audit(
            symbol=symbol,
            action=FAILED_ACTION,
            key=f"history-backfill-failed:{symbol}:{window_end}",
            data={"symbol": symbol, "window_end": window_end.isoformat(), "reason": reason},
            recorded_at=recorded_at,
        )

    def _audit(
        self,
        *,
        symbol: str,
        action: str,
        key: str,
        data: dict[str, object],
        recorded_at: datetime,
    ) -> None:
        from swing_trading_assistant.persistence.champion import _append_audit

        with self._factory.begin() as session:
            instrument_id: uuid.UUID = session.execute(
                text("SELECT id FROM instruments WHERE symbol = :symbol"),
                {"symbol": symbol},
            ).scalar_one()
            _append_audit(
                session,
                action=action,
                entity_type="instrument",
                entity_id=instrument_id,
                idempotency_key=key,
                data=data,
                occurred_at=recorded_at.astimezone(UTC),
            )
