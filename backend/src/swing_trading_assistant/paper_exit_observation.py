"""Fail-closed provider assembly for one coherent Champion Paper exit observation."""

from __future__ import annotations

from collections import OrderedDict, defaultdict
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from threading import Lock
from time import monotonic
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from swing_trading_assistant import execution_diagnostics as diagnostics
from swing_trading_assistant import stale_data
from swing_trading_assistant.brokers import (
    AlpacaOrderStatusClass,
    AlpacaPaperClient,
    AlpacaPaperFill,
    AlpacaPaperOrder,
    AlpacaPaperPosition,
    AlpacaPositionSide,
    PaperOrderSide,
    PaperOrderType,
    PaperTimeInForce,
    classify_order_status,
    client_order_id_for,
)
from swing_trading_assistant.execution import (
    EntryFillFact,
    EntryIntentStatus,
    ExitObservation,
    PaperExit,
    PaperExitCommandKind,
    PaperExitPhase,
)
from swing_trading_assistant.execution.exit_evidence import ExitActionEvidence, ExitEvidenceAction
from swing_trading_assistant.execution.paper_exit import _entry_metrics
from swing_trading_assistant.exit_capabilities import BrokerProtectionFacts
from swing_trading_assistant.ingestion import (
    BarIngestionError,
    MarketSession,
    normalize_market_calendar,
    normalize_massive_daily_bars,
)
from swing_trading_assistant.persistence.paper_execution import (
    canonical_hash,
    validate_circuit_transition,
)
from swing_trading_assistant.planning import PaperTradePlan
from swing_trading_assistant.providers import (
    AlphaVantageEarningsClient,
    AlphaVantageEarningsEvent,
    MassiveClient,
    MassiveTickerProfile,
    MassiveTickerType,
)
from swing_trading_assistant.providers.alpaca_market_data import (
    AlpacaActivationSnapshot,
    AlpacaExitSnapshot,
    AlpacaMarketDataClient,
)
from swing_trading_assistant.strategy.exit_policy import time_exit_due
from swing_trading_assistant.worker import (
    PaperExitClosedSessionFacts,
    PaperExitCycleFacts,
    PaperExitDegradedFacts,
    PaperExitMarketEvidenceFacts,
    PaperExitRequiredBlockedFacts,
)
from swing_trading_assistant.workflows.paper_exit_application import PaperExitBrokerSnapshot

_NEW_YORK = ZoneInfo("America/New_York")
_ORDER_LIMIT = 500
_FILL_LIMIT = 100
_MAX_FILL_PAGES_PER_ORDER = 1000
_MAX_CALENDAR_DAYS = 60
_MARKET_MAX_AGE = timedelta(seconds=5)
_EVENT_LOOKAHEAD_DAYS = 21
_ORDER_LOOKBACK_PADDING = timedelta(days=1)
_SLOW_FACT_MAX_AGE = timedelta(minutes=5)
_SNAPSHOT_ASSEMBLY_MAX_SECONDS = 5.0
# W-35: a later plan in the same exit-supervision cycle may reuse the cycle's
# account-wide positions + broker clock read only while it is at most this old
# at the point of use. The read's own start then also starts that plan's
# collection window, so the full five-second assembly rule still covers it; the
# remaining three seconds are left for the plan's own work after the read.
SHARED_BROKER_READ_REUSE_MAX_SECONDS = 2.0


def _utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class SharedBrokerRead:
    """One account-wide positions + clock read and the collection start it counts from."""

    positions: tuple[AlpacaPaperPosition, ...]
    clock_items: tuple[tuple[str, object], ...] | None
    raw_clock: object
    # The requesting plan's own collection start (taken before its first fact, so
    # earlier than the read itself): a later plan sees the read as OLDER than it is.
    started_at: datetime
    started_monotonic: float


class ExitCycleBrokerReads:
    """Positions and broker clock shared by the plans of ONE exit-supervision cycle.

    Created by the cycle owner (``worker._run_exit_supervision``) and dropped when
    that cycle ends; it is never module-level and never outlives the cycle. A read
    is reused only while it started at or after the requesting plan's ``now``, not
    after that plan's own collection start, and at most
    ``SHARED_BROKER_READ_REUSE_MAX_SECONDS`` (monotonic) before the point of use;
    otherwise it is read again. A failed read is never stored, so an error affects
    only the plan that needed it and the next plan reads again. ``invalidate``
    forces a new read; the cycle owner calls it after any exit command could have
    reached the broker. Reuse never relaxes a check: every plan's own window starts
    at the earlier of its start and the read's start, in wall and monotonic time.
    """

    def __init__(self, broker: AlpacaPaperClient) -> None:
        self.broker = broker
        self._current: SharedBrokerRead | None = None
        self.reads = 0

    def invalidate(self) -> None:
        self._current = None

    @staticmethod
    def clock_for_plan(read: SharedBrokerRead) -> dict[str, Any]:
        """A private copy per plan, so no plan can alter what another plan sees."""
        if read.clock_items is None:
            return read.raw_clock  # type: ignore[return-value]  # rejected as today
        return dict(read.clock_items)

    def read_for(
        self, *, now: datetime, collection_started_at: datetime,
        collection_started_monotonic: float,
    ) -> SharedBrokerRead:
        current = self._current
        if current is not None and self._reusable(
            current, now, collection_started_at, collection_started_monotonic,
        ):
            return current
        self._current = None
        self.reads += 1
        positions = tuple(self.broker.list_positions())
        diagnostics.stage("clock")
        clock = self.broker.clock()
        read = SharedBrokerRead(
            positions=positions,
            clock_items=tuple(clock.items()) if isinstance(clock, dict) else None,
            raw_clock=None if isinstance(clock, dict) else clock,
            started_at=collection_started_at,
            started_monotonic=collection_started_monotonic,
        )
        if read.clock_items is not None and _aware(now) and _aware(collection_started_at) \
                and now <= collection_started_at:
            # A read with unusable timing still serves the requesting plan (whose
            # own checks reject it exactly as before) but is never reused.
            self._current = read
        return read

    @staticmethod
    def _reusable(
        read: SharedBrokerRead, now: datetime, collection_started_at: datetime,
        collection_started_monotonic: float,
    ) -> bool:
        if not (_aware(now) and _aware(collection_started_at)):
            return False
        age = monotonic() - read.started_monotonic
        return (
            now <= read.started_at <= collection_started_at
            and read.started_monotonic <= collection_started_monotonic
            and 0 <= age <= SHARED_BROKER_READ_REUSE_MAX_SECONDS
        )


EMERGENCY_EXIT_STATE_SQL = """
SELECT event_version, state, reason_code, event_hash, evidence, occurred_at
FROM circuit_breaker_events
WHERE scope_type = 'PORTFOLIO'
  AND scope_key = 'CHAMPION_PAPER'
  AND breaker_type = 'EMERGENCY_EXIT'
ORDER BY event_version
LIMIT 101
"""


class EmergencyExitStateSource(Protocol):
    def emergency_exit_required(self, *, plan: PaperTradePlan, now: datetime) -> bool | None: ...


class FillActivitySource(Protocol):
    def list_fill_activities(
        self,
        *,
        broker_order_id: str | None = None,
        page_size: int = 100,
        direction: str = "desc",
        page_token: str | None = None,
    ) -> tuple[AlpacaPaperFill, ...]: ...


class PostgresEmergencyExitStateSource:
    """Read persistent hash-verified breaker state; an empty chain is CLOSED."""

    def __init__(self, factory: sessionmaker[Session]) -> None:
        self._factory = factory

    def emergency_exit_required(self, *, plan: PaperTradePlan, now: datetime) -> bool | None:
        if plan.portfolio != "CHAMPION_PAPER" or not _aware(now):
            return None
        with self._factory.begin() as session:
            session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
            rows = tuple(session.execute(text(EMERGENCY_EXIT_STATE_SQL)).mappings().all())
        if not rows:
            # This breaker has an explicit default-CLOSED policy. Once an event is
            # recorded, its latest state remains authoritative until a transition.
            return False
        if len(rows) > 100:
            return None
        previous_state: str | None = None
        previous_occurred_at: datetime | None = None
        for expected_version, row in enumerate(rows, start=1):
            evidence = row["evidence"]
            state = str(row["state"])
            try:
                validate_circuit_transition(previous_state, state)
            except ValueError:
                return None
            if (
                int(row["event_version"]) != expected_version
                or not isinstance(row["reason_code"], str)
                or not row["reason_code"]
                or not isinstance(evidence, dict)
                or set(evidence) != {"emergency_exit_required"}
                or not isinstance(evidence["emergency_exit_required"], bool)
                or str(row["event_hash"])
                != canonical_hash(
                    {
                        "scope_type": "PORTFOLIO",
                        "scope_key": "CHAMPION_PAPER",
                        "breaker_type": "EMERGENCY_EXIT",
                        "state": row["state"],
                        "reason_code": row["reason_code"],
                        "evidence": evidence,
                    }
                )
            ):
                return None
            occurred_at = row["occurred_at"]
            if (
                not isinstance(occurred_at, datetime)
                or not _aware(occurred_at)
                or occurred_at > now
                or previous_occurred_at is not None
                and occurred_at < previous_occurred_at
            ):
                return None
            previous_state = state
            previous_occurred_at = occurred_at
        latest = rows[-1]
        expected = str(latest["state"]) in {"OPEN", "HALF_OPEN"}
        if latest["evidence"]["emergency_exit_required"] is not expected:
            return None
        return bool(expected)


class PostgresPaperExitObservationSource:
    """Build one provider-coherent exit fact set without fallback assumptions."""

    def __init__(
        self,
        factory: sessionmaker[Session],
        broker: AlpacaPaperClient,
        market_data: AlpacaMarketDataClient,
        market_history: MassiveClient,
        earnings: AlphaVantageEarningsClient,
        *,
        emergency_state: EmergencyExitStateSource | None = None,
        slow_cache: PaperExitSlowFactsCache | None = None,
        poll_seconds: float = 30.0,
        clock: Callable[[], datetime] | None = None,
        action_specific_evidence_enabled: bool = False,
    ) -> None:
        self._broker = broker
        self._market_data = market_data
        self._market_history = market_history
        self._earnings = earnings
        self._emergency = emergency_state or PostgresEmergencyExitStateSource(factory)
        self._slow_cache = slow_cache or PaperExitSlowFactsCache()
        if not 0 < poll_seconds < 285:
            raise ValueError("Slow-facts renewal requires poll interval below 285 seconds.")
        self._refresh_headroom = timedelta(seconds=poll_seconds + 15)
        self._clock = clock or _utc_now
        self._action_specific_evidence_enabled = action_specific_evidence_enabled

    def closed_emergency_clear(self, *, plan: PaperTradePlan, now: datetime) -> bool:
        """Re-read mutable emergency state at closed-proof consumption."""
        return self._emergency.emergency_exit_required(plan=plan, now=now) is False

    def refresh_action_facts(
        self, *, plan: PaperTradePlan, exit: PaperExit, now: datetime,
    ) -> tuple[PaperExitBrokerSnapshot, AlpacaExitSnapshot | None] | None:
        """Bounded dispatch refresh; no new session/event authority is created.

        A complete broker snapshot may contain no protection after confirmed
        cancellation. The caller must prove its durable cancellation/reservation
        and original action deadlines before interpreting that gap or restoring.
        Quote failure never fabricates quote/trade evidence or broker freshness.
        """
        return self._refresh(plan=plan, exit=exit, now=now, allow_closed=False)

    def refresh_restore_facts(
        self, *, plan: PaperTradePlan, exit: PaperExit, now: datetime,
    ) -> tuple[PaperExitBrokerSnapshot, AlpacaExitSnapshot | None] | None:
        """W-42 / PS-108: ``refresh_action_facts`` that also accepts a closed clock.

        The same reads and checks. A closed broker clock is accepted only with a
        valid ``next_open``; the snapshot then carries
        ``regular_session_open=False`` and no quote is read. The application lets
        such a snapshot authorize RESTORE_PRIOR_PROTECTION and nothing else.
        """
        return self._refresh(plan=plan, exit=exit, now=now, allow_closed=True)

    def _refresh(
        self, *, plan: PaperTradePlan, exit: PaperExit, now: datetime, allow_closed: bool,
    ) -> tuple[PaperExitBrokerSnapshot, AlpacaExitSnapshot | None] | None:
        if not _local_identity_valid(plan, exit, now):
            _refresh_rejected(plan.symbol, "IDENTITY_INVALID")
            return None
        started = self._clock()
        started_monotonic = monotonic()
        try:
            orders = self._broker.list_orders(
                status="all", limit=_ORDER_LIMIT, direction="asc",
                after=max(plan.valid_from.astimezone(UTC) - _ORDER_LOOKBACK_PADDING,
                          now - timedelta(days=45)), symbols=(plan.symbol,),
            )
            if len(orders) >= _ORDER_LIMIT:
                _refresh_rejected(plan.symbol, "ORDER_LIMIT_REACHED")
                return None
            ids = _current_plan_fill_order_ids(plan, exit, orders)
            if ids is None:
                _refresh_rejected(plan.symbol, "BROKER_FACTS_INVALID")
                return None
            fills = _complete_order_fill_history(self._broker, symbol=plan.symbol,
                                                broker_order_ids=ids)
            if fills is None:
                _refresh_rejected(plan.symbol, "FILL_HISTORY_INVALID")
                return None
            positions = self._broker.list_positions()
            clock = self._broker.clock()
            received = self._clock()
            raw_clock = clock.get("timestamp")
            is_open = clock.get("is_open")
            if (
                not isinstance(raw_clock, str)
                or not isinstance(is_open, bool)
                or (is_open is False and not allow_closed)
            ):
                _refresh_rejected(plan.symbol, "CLOCK_INVALID")
                return None
            clock_at = datetime.fromisoformat(raw_clock.replace("Z", "+00:00"))
            if (not all(_aware(t) for t in (started, received, clock_at))
                    or not now <= started <= received
                    or not timedelta(0) <= received - started <= _MARKET_MAX_AGE
                    or not timedelta(0) <= received - clock_at <= _MARKET_MAX_AGE
                    or not 0 <= monotonic() - started_monotonic <= 5):
                _refresh_rejected(plan.symbol, "ASSEMBLY_EXPIRED")
                return None
            if is_open is False:
                # PS-108: closed only with a valid next open (as facts_for_exit).
                raw_next = clock.get("next_open")
                if not isinstance(raw_next, str):
                    _refresh_rejected(plan.symbol, "CLOSED_SESSION_INVALID")
                    return None
                next_open = datetime.fromisoformat(raw_next.replace("Z", "+00:00"))
                if (
                    not _aware(next_open)
                    or not received < next_open <= received + timedelta(days=10)
                ):
                    _refresh_rejected(plan.symbol, "CLOSED_SESSION_INVALID")
                    return None
            facts = _broker_facts(plan, exit, orders, fills, positions, received)
            if facts is None:
                _refresh_rejected(plan.symbol, "BROKER_FACTS_INVALID")
                return None
            snapshot = PaperExitBrokerSnapshot(
                observed_at=received, complete=True, regular_session_open=is_open,
                symbol=plan.symbol, position_quantity=facts.position_quantity,
                available_long_quantity=facts.available_quantity,
                aggregate_open_sell_quantity=facts.open_sell_quantity,
                entry_order=facts.entry_order, protective_orders=facts.open_protective_orders,
                recent_orders=facts.recent_orders, recent_fills=facts.recent_fills,
            )
        except (ArithmeticError, KeyError, RuntimeError, TypeError, ValueError):
            _refresh_rejected(plan.symbol, "PROVIDER_ERROR")
            return None
        if not snapshot.regular_session_open:
            return snapshot, None  # PS-108: no quote is read while closed.
        try:
            market = self._market_data.exit_snapshot(plan.symbol)
            completed = self._clock()
            if (not _aware(completed)
                    or not timedelta(0) <= completed - received <= _MARKET_MAX_AGE
                    or not _exit_quote_is_current(market, plan.symbol, completed)):
                return snapshot, None
            return snapshot, _quote_priced(market, completed)
        except (ArithmeticError, KeyError, RuntimeError, TypeError, ValueError):
            return snapshot, None

    def begin_exit_cycle(self) -> ExitCycleBrokerReads:
        """Shared positions/clock reads for one exit-supervision cycle (W-35)."""
        return ExitCycleBrokerReads(self._broker)

    @diagnostics.observed_collection
    def facts_for_exit(
        self, *, plan: PaperTradePlan, exit: PaperExit, now: datetime,
        cycle_reads: ExitCycleBrokerReads | None = None,
    ) -> (
        PaperExitCycleFacts | PaperExitClosedSessionFacts | PaperExitRequiredBlockedFacts
        | BrokerProtectionFacts | None
    ):
        diagnostics.stage("identity")
        if not _local_identity_valid(plan, exit, now):
            diagnostics.reject("IDENTITY_INVALID")
            return None
        started_at = monotonic()
        facts_started_at = self._clock()
        required: PaperExitRequiredBlockedFacts | None = None
        protection: BrokerProtectionFacts | None = None
        broker_facts: _BrokerFacts | None = None
        slow: _SlowFacts | None = None
        emergency: bool | None = None

        def limited_facts() -> PaperExitRequiredBlockedFacts | BrokerProtectionFacts | None:
            if broker_facts is not None and emergency is not None:
                # Recheck obligation timing after a slow/failed market request.
                due = _required_exit_without_market(
                    plan, exit, broker_facts, self._clock(), emergency=emergency, slow=slow,
                )
                return due or required or protection
            return required
        try:
            diagnostics.stage("emergency")
            emergency = self._emergency.emergency_exit_required(plan=plan, now=now)
            if emergency is None:
                diagnostics.reject("EMERGENCY_UNAVAILABLE")
                return None
            after = max(
                plan.valid_from.astimezone(UTC) - _ORDER_LOOKBACK_PADDING,
                now - timedelta(days=45),
            )
            diagnostics.stage("orders")
            orders = self._broker.list_orders(
                status="all",
                limit=_ORDER_LIMIT,
                direction="asc",
                after=after,
                symbols=(plan.symbol,),
            )
            diagnostics.stage("fills")
            fill_order_ids = _current_plan_fill_order_ids(plan, exit, orders)
            if fill_order_ids is None:
                diagnostics.reject("FILL_HISTORY_INVALID")
                return None
            fills = _complete_order_fill_history(
                self._broker,
                symbol=plan.symbol,
                broker_order_ids=fill_order_ids,
            )
            if fills is None:
                diagnostics.reject("FILL_HISTORY_INVALID")
                return None
            diagnostics.stage("positions")
            if cycle_reads is None:
                positions = self._broker.list_positions()
            else:
                if cycle_reads.broker is not self._broker:
                    raise ValueError("Cycle broker reads belong to another broker.")
                shared = cycle_reads.read_for(
                    now=now, collection_started_at=facts_started_at,
                    collection_started_monotonic=started_at,
                )
                positions = shared.positions
                clock = ExitCycleBrokerReads.clock_for_plan(shared)
                # The shared read's own start opens this plan's collection window,
                # so every age check below measures from the earlier of the two.
                # It can only make the window longer (stricter), never shorter.
                if _aware(facts_started_at) and _aware(shared.started_at):
                    facts_started_at = min(facts_started_at, shared.started_at)
                started_at = min(started_at, shared.started_monotonic)
            if len(orders) >= _ORDER_LIMIT:
                diagnostics.reject("ORDER_LIMIT_REACHED")
                return None
            diagnostics.stage("clock")
            if cycle_reads is None:
                clock = self._broker.clock()
            if not isinstance(clock.get("is_open"), bool):
                diagnostics.reject("CLOCK_INVALID")
                return None
            if clock["is_open"] is False:
                diagnostics.stage("closed_session")
                if not _aware(facts_started_at) or facts_started_at < now:
                    diagnostics.reject("COLLECTION_CLOCK_INVALID")
                    return None
                if not isinstance(clock.get("timestamp"), str) or not isinstance(
                    clock.get("next_open"), str
                ):
                    diagnostics.reject("CLOSED_SESSION_INVALID")
                    return None
                received_at = self._clock()
                clock_at = datetime.fromisoformat(clock["timestamp"].replace("Z", "+00:00"))
                next_open = datetime.fromisoformat(clock["next_open"].replace("Z", "+00:00"))
                if (
                    not all(_aware(value) for value in (received_at, clock_at, next_open))
                    or not timedelta(0) <= received_at - facts_started_at < _MARKET_MAX_AGE
                    or not timedelta(0) <= received_at - clock_at <= _MARKET_MAX_AGE
                    or not received_at < next_open <= received_at + timedelta(days=10)
                ):
                    diagnostics.reject("CLOSED_SESSION_INVALID",
                        cycle_age_ms=diagnostics.age_ms(received_at, now),
                        assembly_limit_ms=5000)
                    stale_data.record_skip(
                        "EXIT", plan.symbol, "CLOSED_SESSION_FACTS_STALE", received_at)
                    return None
                diagnostics.stage("calendar")
                sessions = normalize_market_calendar(
                    self._broker.calendar(
                        received_at.astimezone(_NEW_YORK).date(),
                        next_open.astimezone(_NEW_YORK).date(),
                    )
                )
                if (
                    _regular_session_open(sessions, received_at)
                    or not any(session.open_at == next_open for session in sessions)
                    or any(received_at < session.open_at < next_open for session in sessions)
                ):
                    diagnostics.reject("CALENDAR_INVALID")
                    return None
                completed_at = self._clock()
                completed_monotonic = monotonic()
                diagnostics.stage("assembly")
                if (
                    not _aware(completed_at)
                    or not timedelta(0) <= completed_at - received_at <= _MARKET_MAX_AGE
                    or not timedelta(0) <= completed_at - clock_at <= _MARKET_MAX_AGE
                    or not timedelta(0) <= completed_at - facts_started_at < _MARKET_MAX_AGE
                    or completed_at >= next_open
                    or not 0 <= monotonic() - started_at < _SNAPSHOT_ASSEMBLY_MAX_SECONDS
                ):
                    diagnostics.reject("ASSEMBLY_EXPIRED",
                        cycle_age_ms=diagnostics.age_ms(completed_at, now),
                        collection_ms=diagnostics.age_ms(completed_at, facts_started_at),
                        assembly_limit_ms=5000)
                    stale_data.record_skip(
                        "EXIT", plan.symbol, "CLOSED_SESSION_FACTS_STALE", completed_at)
                    return None
                diagnostics.stage("broker_validation")
                broker_facts = _broker_facts(plan, exit, orders, fills, positions, completed_at)
                if broker_facts is None:
                    diagnostics.reject("BROKER_FACTS_INVALID")
                    return None
                closed_facts = PaperExitClosedSessionFacts(
                    setup_key=plan.setup_key,
                    plan_decision_hash=plan.decision_hash,
                    entry_client_order_id=exit.entry_client_order_id,
                    broker_snapshot=PaperExitBrokerSnapshot(
                        observed_at=completed_at,
                        complete=True,
                        regular_session_open=False,
                        symbol=plan.symbol,
                        position_quantity=broker_facts.position_quantity,
                        available_long_quantity=broker_facts.available_quantity,
                        aggregate_open_sell_quantity=broker_facts.open_sell_quantity,
                        entry_order=broker_facts.entry_order,
                        protective_orders=broker_facts.open_protective_orders,
                        recent_orders=broker_facts.recent_orders,
                        recent_fills=broker_facts.recent_fills,
                    ),
                    clock_observed_at=clock_at,
                    next_open=next_open,
                    entry_fills=broker_facts.entry_fills,
                    confirmed_protective_quantity=broker_facts.protective_quantity,
                    confirmed_stop=broker_facts.confirmed_stop,
                    emergency_exit_required=emergency,
                    collection_started_at=facts_started_at,
                    collection_started_monotonic=started_at,
                    collection_completed_monotonic=completed_monotonic,
                )
                if not closed_facts.timing_is_current(now=self._clock(), monotonic_now=monotonic()):
                    diagnostics.reject("ASSEMBLY_EXPIRED")
                    stale_data.record_skip(
                        "EXIT", plan.symbol, "CLOSED_SESSION_FACTS_STALE", self._clock())
                    return None
                stale_data.record_fresh("EXIT", plan.symbol, completed_at)
                return closed_facts
            diagnostics.stage("broker_validation")
            broker_received_at = self._clock()
            broker_collection_seconds = monotonic() - started_at
            if not _aware(broker_received_at) or broker_received_at < now:
                diagnostics.reject("BROKER_FACTS_INVALID")
                return None
            broker_facts = _broker_facts(
                plan, exit, orders, fills, positions, broker_received_at
            )
            if broker_facts is None:
                diagnostics.reject("BROKER_FACTS_INVALID")
                return None
            required = _required_exit_without_market(
                plan, exit, broker_facts, broker_received_at, emergency=emergency,
            )
            calendar_start = _calendar_start(
                plan, broker_facts.entry_fills, broker_received_at
            )
            calendar_end = broker_received_at.astimezone(_NEW_YORK).date() + timedelta(
                days=_EVENT_LOOKAHEAD_DAYS
            )
            if not 0 <= (calendar_end - calendar_start).days <= _MAX_CALENDAR_DAYS:
                diagnostics.reject("BROKER_FACTS_INVALID")
                return None
            diagnostics.stage("slow_facts")
            slow = self._slow_facts(
                symbol=plan.symbol,
                calendar_start=calendar_start,
                calendar_end=calendar_end,
                entry_fills=broker_facts.entry_fills,
                now=broker_received_at,
            )
            if slow is None:
                diagnostics.reject("SLOW_FACTS_UNAVAILABLE")
                return required
            required = _required_exit_without_market(
                plan, exit, broker_facts, broker_received_at, emergency=emergency, slow=slow,
            )
            protection = _broker_protection_facts(
                plan, exit, broker_facts, slow, clock, started_at=facts_started_at,
                observed_at=broker_received_at, collection_seconds=broker_collection_seconds,
                emergency=emergency,
            )
            # Read prices last: a cold calendar/history/event refresh must not
            # consume the market snapshot's five-second freshness budget.
            diagnostics.stage("market_snapshot")
            exit_reader = getattr(self._market_data, "exit_snapshot", None)
            action_specific = (
                self._action_specific_evidence_enabled or exit.observation_evidence_version == 1
            ) and callable(exit_reader)
            if action_specific:
                assert callable(exit_reader)
                market = exit_reader(plan.symbol)
            else:
                market = self._market_data.activation_snapshot(plan.symbol)
            stop = exit.previous_confirmed_stop or plan.initial_stop
            if any(isinstance(p, Decimal) and p.is_finite() and p > 0 and p <= stop
                   for p in (market.bid, market.last_trade)):
                # Known stop-crossing evidence cannot be hidden by an order-presence report.
                protection = None
            received_at = self._clock()
            if not _aware(received_at):
                diagnostics.reject("MARKET_INVALID")
                return limited_facts()
            required = _required_exit_without_market(
                plan, exit, broker_facts, received_at, emergency=emergency, slow=slow,
            )
            diagnostics.stage("market_validation")
            diagnostics.market_ages(market, received_at, exit.last_observed_at)
            # Owner decision 2: a fresh quote supplies the reference price when the
            # last trade is sparse/stale; quote age remains the only market gate.
            market = _quote_priced(market, received_at)
            clock_elapsed = received_at - broker_received_at
            if (
                not timedelta(0)
                <= clock_elapsed
                <= timedelta(seconds=_SNAPSHOT_ASSEMBLY_MAX_SECONDS)
                or not (_exit_quote_is_current(market, plan.symbol, received_at)
                        if action_specific else _quote_is_current(
                            market, plan.symbol, received_at, reporting_only=True))
                or not slow.refreshed_at <= received_at < slow.expires_at
                or calendar_end
                != received_at.astimezone(_NEW_YORK).date()
                + timedelta(days=_EVENT_LOOKAHEAD_DAYS)
            ):
                diagnostics.reject("MARKET_INVALID",
                    collection_ms=diagnostics.age_ms(received_at, facts_started_at),
                    cycle_age_ms=diagnostics.age_ms(received_at, now),
                    assembly_limit_ms=5000)
                if not _exit_quote_is_current(market, plan.symbol, received_at):
                    stale_data.record_skip("EXIT", plan.symbol, "QUOTE_STALE", received_at)
                elif not timedelta(0) <= clock_elapsed <= timedelta(
                    seconds=_SNAPSHOT_ASSEMBLY_MAX_SECONDS
                ):
                    stale_data.record_skip(
                        "EXIT", plan.symbol, "BROKER_SNAPSHOT_STALE", received_at)
                return limited_facts()
            regular_session_open = _regular_session_open(slow.sessions, received_at)
            holding_day = _holding_day(slow.sessions, broker_facts.entry_fills, received_at)
            if holding_day is None:
                diagnostics.reject("MARKET_INVALID")
                return limited_facts()
        except (
            ArithmeticError, BarIngestionError, KeyError, RuntimeError, TypeError, ValueError,
        ) as error:
            diagnostics.reject(
                "INVALID_RESPONSE"
                if isinstance(error, (ValueError, TypeError, KeyError, ArithmeticError))
                else "PROVIDER_ERROR"
            )
            return limited_facts()
        diagnostics.stage("assembly")
        if monotonic() - started_at > _SNAPSHOT_ASSEMBLY_MAX_SECONDS:
            diagnostics.reject("ASSEMBLY_EXPIRED",
                collection_ms=diagnostics.age_ms(received_at, facts_started_at),
                assembly_limit_ms=5000)
            stale_data.record_skip("EXIT", plan.symbol, "BROKER_SNAPSHOT_STALE", received_at)
            return limited_facts()

        diagnostics.stage("exit_validation")
        close_at = next((session.close_at for session in slow.sessions
                         if session.open_at <= received_at < session.close_at), None)
        action_evidence = None
        if action_specific and close_at is not None:
            trade_current = _exit_trade_is_current(market, received_at)
            if broker_facts.position_quantity == 0 or broker_facts.protective_triggered:
                action = ExitEvidenceAction.BROKER_RECONCILIATION
            elif required is not None:
                action = ExitEvidenceAction.MANDATORY_EXIT
            elif exit.phase in {PaperExitPhase.FIRST_REDUCTION_PENDING,
                                PaperExitPhase.RUNNER_STOP_PENDING,
                                PaperExitPhase.PROTECTION_RESTORE_PENDING,
                                PaperExitPhase.FULL_EXIT_PENDING}:
                action = ExitEvidenceAction.BROKER_RECONCILIATION
            elif exit.phase is PaperExitPhase.RUNNER:
                action = ExitEvidenceAction.RUNNER_STOP
            else:
                action = (ExitEvidenceAction.TRADE_TARGET if trade_current
                          else ExitEvidenceAction.BROKER_RECONCILIATION)
            action_evidence = ExitActionEvidence(
                action=action, plan_decision_hash=plan.decision_hash, symbol=plan.symbol,
                evaluated_at=received_at, broker_observed_at=broker_received_at,
                quote_at=market.quote_at, bid=market.bid, ask=market.ask,
                trade_at=market.trade_at, last_trade=market.last_trade,
                events_valid_until=slow.expires_at, session_close_at=close_at,
                complete_close=slow.highest_complete_close,
                complete_close_at=slow.highest_complete_close_at,
                complete_history_verified=True,
            )
            if action_evidence.validation_codes(received_at):
                diagnostics.reject("EXIT_FACTS_INVALID")
                return limited_facts()
        observation = ExitObservation(
            setup_key=plan.setup_key,
            plan_decision_hash=plan.decision_hash,
            symbol=plan.symbol,
            observed_at=received_at,
            broker_observed_at=broker_received_at if action_specific else received_at,
            broker_snapshot_complete=True,
            event_snapshot_current=True,
            market_snapshot_current=(True if action_evidence is not None
                                     else _market_is_current(market, plan.symbol, received_at)),
            regular_session_open=regular_session_open,
            entry_client_order_id=exit.entry_client_order_id,
            entry_intent_status=broker_facts.entry_status,
            entry_fills=broker_facts.entry_fills,
            broker_position_quantity=broker_facts.position_quantity,
            broker_available_long_quantity=broker_facts.available_quantity,
            aggregate_open_sell_quantity=broker_facts.open_sell_quantity,
            confirmed_protective_quantity=broker_facts.protective_quantity,
            confirmed_stop=broker_facts.confirmed_stop,
            protective_triggered_or_filled=broker_facts.protective_triggered,
            emergency_exit_required=emergency,
            mandatory_event_exit_due=slow.mandatory_event_exit,
            holding_day=holding_day,
            session_close_at=close_at,
            last_trade=market.last_trade,
            last_trade_at=market.trade_at,
            highest_complete_close=slow.highest_complete_close,
            highest_complete_close_at=slow.highest_complete_close_at,
            completed_closes=slow.completed_closes,
            completed_closes_at=slow.completed_closes_at,
            completed_closes_expected_at=slow.completed_closes_expected_at,
            complete_close_through_at=slow.complete_close_through_at,
            first_reduction_filled_quantity=broker_facts.first_reduction_filled,
            first_reduction_client_order_id=broker_facts.first_reduction_client_id,
            first_reduction_order_terminal=broker_facts.first_reduction_terminal,
            runner_stop_client_order_id=broker_facts.runner_stop_client_id,
            runner_stop_order_terminal=broker_facts.runner_stop_terminal,
            full_exit_client_order_id=broker_facts.full_exit_client_id,
            full_exit_order_terminal=broker_facts.full_exit_terminal,
            full_exit_open_quantity=broker_facts.full_exit_open_quantity,
            full_exit_submitted_at=broker_facts.full_exit_submitted_at,
            first_reduction_open_quantity=broker_facts.first_reduction_open_quantity,
            first_reduction_submitted_at=broker_facts.first_reduction_submitted_at,
            action_evidence=action_evidence,
        )
        snapshot = PaperExitBrokerSnapshot(
            observed_at=broker_received_at if action_specific else received_at,
            complete=True,
            regular_session_open=regular_session_open,
            symbol=plan.symbol,
            position_quantity=broker_facts.position_quantity,
            available_long_quantity=broker_facts.available_quantity,
            aggregate_open_sell_quantity=broker_facts.open_sell_quantity,
            entry_order=broker_facts.entry_order,
            protective_orders=broker_facts.open_protective_orders,
            recent_orders=broker_facts.recent_orders,
            recent_fills=broker_facts.recent_fills,
        )
        try:
            close_at = next((session.close_at for session in slow.sessions
                             if session.open_at <= received_at < session.close_at), None)
            if not observation.market_snapshot_current:
                if required is not None:
                    return required
                if exit.phase not in {PaperExitPhase.INITIAL_PROTECTION, PaperExitPhase.RUNNER}:
                    diagnostics.reject("EXIT_FACTS_INVALID")
                    return None
                if close_at is None:
                    diagnostics.reject("EXIT_FACTS_INVALID")
                    return None
                return PaperExitDegradedFacts(
                    observation, snapshot, market.quote_at, market.bid, market.ask,
                    facts_started_at, slow.expires_at, close_at,
                    protection,
                )
            stale_data.record_fresh("EXIT", plan.symbol, received_at)
            if close_at is not None:
                return PaperExitMarketEvidenceFacts(
                    observation, snapshot, market.quote_at, market.bid, market.ask,
                    facts_started_at, slow.expires_at, close_at,
                    protection,
                )
            return PaperExitCycleFacts(observation, snapshot)
        except ValueError:
            diagnostics.reject("EXIT_FACTS_INVALID")
            return required


    def _slow_facts(
        self,
        *,
        symbol: str,
        calendar_start: date,
        calendar_end: date,
        entry_fills: tuple[EntryFillFact, ...],
        now: datetime,
    ) -> _SlowFacts | None:
        key = _SlowFactsKey(
            symbol,
            calendar_start,
            calendar_end,
            entry_fills[0].filled_at.astimezone(_NEW_YORK).date() if entry_fills else None,
        )
        cached = self._slow_cache.current(key, now)
        if cached is not None:
            diagnostics.slow_facts_evidence(symbol, cached.refreshed_at, cached.expires_at,
                                           now, self._refresh_headroom, "SLOW_CACHE_HIT")
            for source in cached.expiry_sources:
                diagnostics.capability_deadline(symbol, source, cached.expires_at, now)
            if (cached.expires_at - now > self._refresh_headroom
                    or _slow_facts_expiry(cached.sessions, now) <= cached.expires_at
                    or not self._slow_cache.reserve_early_refresh(key, cached)):
                return cached
            diagnostics.slow_facts_evidence(symbol, cached.refreshed_at, cached.expires_at,
                                           now, self._refresh_headroom, "SLOW_REFRESH_ATTEMPT")
        try:
            result = self._read_slow_facts(symbol=symbol, calendar_start=calendar_start,
                calendar_end=calendar_end, entry_fills=entry_fills, now=now)
        except Exception:
            if cached is None:
                raise
            result = None
        if result is None:
            if cached is not None:
                diagnostics.slow_facts_evidence(symbol, cached.refreshed_at, cached.expires_at,
                                               now, self._refresh_headroom, "SLOW_REFRESH_FAILED")
            # Keep original source times. The consumer checks expiry after collection.
            return cached
        self._slow_cache.replace(key, result)
        diagnostics.slow_facts_evidence(symbol, result.refreshed_at, result.expires_at,
                                       now, self._refresh_headroom, "SLOW_REFRESH_SUCCESS")
        for source in result.expiry_sources:
            diagnostics.capability_deadline(symbol, source, result.expires_at, now)
        return result

    def _read_slow_facts(
        self, *, symbol: str, calendar_start: date, calendar_end: date,
        entry_fills: tuple[EntryFillFact, ...], now: datetime,
    ) -> _SlowFacts | None:
        diagnostics.stage("calendar")
        sessions = normalize_market_calendar(self._broker.calendar(calendar_start, calendar_end))
        if not sessions:
            return None
        diagnostics.stage("history")
        highest_close, highest_close_at, closes, closes_at = _complete_close_history(
            self._market_history,
            symbol,
            sessions,
            entry_fills,
            now,
        )
        diagnostics.stage("events")
        mandatory_event_exit = mandatory_event_exit_from_providers(
            self._market_history,
            self._earnings,
            symbol,
            sessions,
            now,
        )
        if mandatory_event_exit is None:
            return None
        result = _SlowFacts(
            sessions=sessions,
            highest_complete_close=highest_close,
            highest_complete_close_at=highest_close_at,
            completed_closes=closes,
            completed_closes_at=closes_at,
            completed_closes_expected_at=_expected_complete_close(sessions, now),
            mandatory_event_exit=mandatory_event_exit,
            refreshed_at=now,
            expires_at=_slow_facts_expiry(sessions, now),
            expiry_sources=_slow_facts_expiry_sources(sessions, now),
            complete_close_through_at=(
                None if highest_close is None
                else _complete_close_through(sessions, entry_fills, now)
            ),
        )
        return result


@dataclass(frozen=True, slots=True)
class _SlowFactsKey:
    symbol: str
    calendar_start: date
    calendar_end: date
    entry_session: date | None


@dataclass(frozen=True, slots=True)
class _SlowFacts:
    sessions: tuple[MarketSession, ...]
    highest_complete_close: Decimal | None
    highest_complete_close_at: datetime | None
    mandatory_event_exit: bool
    refreshed_at: datetime
    expires_at: datetime
    expiry_sources: tuple[str, ...] = ()
    completed_closes: tuple[Decimal, ...] = ()
    completed_closes_at: datetime | None = None
    completed_closes_expected_at: datetime | None = None
    complete_close_through_at: datetime | None = None


class PaperExitSlowFactsCache:
    """Retain independently expiring slow facts across a bounded set of holdings."""

    MAX_ENTRIES = 128

    def __init__(self) -> None:
        self._lock = Lock()
        self._values: OrderedDict[_SlowFactsKey, _SlowFacts] = OrderedDict()
        self._early_attempts: dict[_SlowFactsKey, datetime] = {}

    def reserve_early_refresh(self, key: _SlowFactsKey, cached: _SlowFacts) -> bool:
        """One attempt per original cache generation; failures cannot loop every tick."""
        with self._lock:
            if self._early_attempts.get(key) == cached.refreshed_at:
                return False
            self._early_attempts[key] = cached.refreshed_at
            return True

    def current(self, key: _SlowFactsKey, now: datetime) -> _SlowFacts | None:
        with self._lock:
            cached = self._values.get(key)
            if cached is None or now < cached.refreshed_at:
                return None
            if now >= cached.expires_at:
                del self._values[key]
                self._early_attempts.pop(key, None)
                return None
            self._values.move_to_end(key)
            return cached

    def replace(self, key: _SlowFactsKey, value: _SlowFacts) -> None:
        with self._lock:
            self._values[key] = value
            self._values.move_to_end(key)
            while len(self._values) > self.MAX_ENTRIES:
                evicted, _ = self._values.popitem(last=False)
                self._early_attempts.pop(evicted, None)


class _BrokerFacts:
    def __init__(self) -> None:
        self.entry_order: AlpacaPaperOrder | None = None
        self.entry_status = EntryIntentStatus.WORKING
        self.entry_fills: tuple[EntryFillFact, ...] = ()
        self.position_quantity = 0
        self.available_quantity = 0
        self.open_sell_quantity = 0
        self.protective_quantity = 0
        self.confirmed_stop: Decimal | None = None
        self.protective_triggered = False
        self.first_reduction_filled = 0
        self.first_reduction_client_id: str | None = None
        self.first_reduction_terminal = False
        self.runner_stop_client_id: str | None = None
        self.runner_stop_terminal = False
        self.full_exit_client_id: str | None = None
        self.full_exit_terminal = False
        self.full_exit_open_quantity = 0
        self.full_exit_submitted_at: datetime | None = None
        self.first_reduction_open_quantity = 0
        self.first_reduction_submitted_at: datetime | None = None
        self.open_protective_orders: tuple[AlpacaPaperOrder, ...] = ()
        self.recent_orders: tuple[AlpacaPaperOrder, ...] = ()
        self.recent_fills: tuple[AlpacaPaperFill, ...] = ()


def _broker_protection_facts(
    plan: PaperTradePlan, exit: PaperExit, broker: _BrokerFacts, slow: _SlowFacts,
    clock: dict[str, object], *, started_at: datetime, observed_at: datetime,
    collection_seconds: float, emergency: bool,
) -> BrokerProtectionFacts | None:
    """Retain the original broker collection time, independently of the later price request."""
    raw = clock.get("timestamp")
    if not isinstance(raw, str):
        return None
    try:
        clock_at = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if not slow.refreshed_at <= observed_at < slow.expires_at:
        return None
    close_at = next((s.close_at for s in slow.sessions
                     if s.open_at <= observed_at < s.close_at), None)
    holding_day = _holding_day(slow.sessions, broker.entry_fills, observed_at)
    if close_at is None or holding_day is None:
        return None
    snapshot = PaperExitBrokerSnapshot(
        observed_at=observed_at, complete=True, regular_session_open=True, symbol=plan.symbol,
        position_quantity=broker.position_quantity,
        available_long_quantity=broker.available_quantity,
        aggregate_open_sell_quantity=broker.open_sell_quantity, entry_order=broker.entry_order,
        protective_orders=broker.open_protective_orders, recent_orders=broker.recent_orders,
        recent_fills=broker.recent_fills,
    )
    return BrokerProtectionFacts(
        plan.setup_key, plan.decision_hash, exit.entry_client_order_id, snapshot,
        broker.entry_fills, broker.first_reduction_filled, broker.protective_quantity,
        broker.confirmed_stop, broker.entry_status, started_at, clock_at, collection_seconds,
        slow.expires_at, close_at, holding_day, emergency, slow.mandatory_event_exit,
        broker.protective_triggered,
        slow.completed_closes, slow.completed_closes_at, slow.completed_closes_expected_at,
    )


def _required_exit_without_market(
    plan: PaperTradePlan, exit: PaperExit, broker: _BrokerFacts, detected_at: datetime,
    *, emergency: bool, slow: _SlowFacts | None = None,
) -> PaperExitRequiredBlockedFacts | None:
    """Detect an obligation without inventing permission to dispatch it."""
    if (not _aware(detected_at) or broker.position_quantity <= 0
            or exit.phase is PaperExitPhase.CLOSED):
        return None
    action = None
    if broker.protective_triggered:
        action = "PROTECTIVE_TRIGGER_REVIEW"
    elif emergency:
        action = "EMERGENCY_EXIT"
    elif slow is not None and slow.refreshed_at <= detected_at:
        holding_day = _holding_day(slow.sessions, broker.entry_fills, detected_at)
        if detected_at < slow.expires_at and slow.mandatory_event_exit:
            action = "EVENT_EXIT"
        elif holding_day is not None and _slow_time_exit_due(
            plan, exit, broker, slow, holding_day, detected_at,
        ):
            action = "TIME_EXIT"
    if action is None:
        return None
    return PaperExitRequiredBlockedFacts(
        plan.setup_key, plan.decision_hash, plan.symbol, exit.entry_client_order_id,
        detected_at, action,
    )


def _refresh_rejected(symbol: str, reason: str) -> None:
    """Name the failed check of a dispatch refresh (existing wire tokens only)."""
    with diagnostics.collection(symbol):
        diagnostics.stage("broker_validation")
        diagnostics.reject(reason)


def _current_plan_fill_order_ids(
    plan: PaperTradePlan,
    exit: PaperExit,
    orders: tuple[AlpacaPaperOrder, ...],
) -> tuple[str, ...] | None:
    """Select only current-plan system orders whose broker facts report fills."""
    current_ids = _current_plan_order_ids(plan, exit)
    selected: list[str] = []
    for order in orders:
        if order.symbol != plan.symbol:
            return None
        if not order.client_order_id.startswith("sta-v1-"):
            continue
        submitted_at = _order_submitted_at(order)
        if submitted_at is None:
            return None
        if (
            order.client_order_id in current_ids or submitted_at >= plan.valid_from
        ) and order.filled_quantity > 0:
            selected.append(order.broker_order_id)
    if len(selected) != len(set(selected)):
        return None
    return tuple(sorted(selected))


def _complete_order_fill_history(
    broker: FillActivitySource,
    *,
    symbol: str,
    broker_order_ids: tuple[str, ...],
) -> tuple[AlpacaPaperFill, ...] | None:
    """Read complete exact-order fill histories with monotonic opaque pagination."""
    by_activity_id: dict[str, AlpacaPaperFill] = {}
    for broker_order_id in broker_order_ids:
        page_token: str | None = None
        seen_tokens: set[str] = set()
        previous_transaction_at: datetime | None = None
        for _ in range(_MAX_FILL_PAGES_PER_ORDER):
            page = broker.list_fill_activities(
                broker_order_id=broker_order_id,
                page_size=_FILL_LIMIT,
                direction="asc",
                page_token=page_token,
            )
            if not page:
                break
            page_new = 0
            for fill in page:
                if (
                    fill.broker_order_id != broker_order_id
                    or fill.symbol != symbol
                    or not _aware(fill.transaction_at)
                    or previous_transaction_at is not None
                    and fill.transaction_at < previous_transaction_at
                ):
                    return None
                previous_transaction_at = fill.transaction_at
                previous = by_activity_id.get(fill.activity_id)
                if previous is not None:
                    if previous != fill:
                        return None
                    continue
                by_activity_id[fill.activity_id] = fill
                page_new += 1
            if len(page) < _FILL_LIMIT:
                break
            next_token = page[-1].activity_id
            if not next_token or next_token in seen_tokens or page_new == 0:
                return None
            seen_tokens.add(next_token)
            page_token = next_token
        else:
            return None
    return tuple(
        sorted(
            by_activity_id.values(),
            key=lambda fill: (fill.transaction_at, fill.activity_id),
        )
    )


def _broker_facts(
    plan: PaperTradePlan,
    exit: PaperExit,
    orders: tuple[AlpacaPaperOrder, ...],
    fills: tuple[AlpacaPaperFill, ...],
    positions: tuple[AlpacaPaperPosition, ...],
    now: datetime,
) -> _BrokerFacts | None:
    facts = _BrokerFacts()
    if len({order.broker_order_id for order in orders}) != len(orders) or len(
        {order.client_order_id for order in orders}
    ) != len(orders):
        return None
    if any(order.symbol != plan.symbol for order in orders):
        return None
    current_ids = _current_plan_order_ids(plan, exit)
    plan_orders: list[AlpacaPaperOrder] = []
    for order in orders:
        if not order.client_order_id.startswith("sta-v1-"):
            continue
        submitted_at = _order_submitted_at(order)
        if submitted_at is None:
            return None
        if order.client_order_id in current_ids or submitted_at >= plan.valid_from:
            plan_orders.append(order)
            continue
        if not _terminal(order):
            return None
    if any(
        order not in plan_orders
        and classify_order_status(order.status)
        in {
            AlpacaOrderStatusClass.WORKING,
            AlpacaOrderStatusClass.PARTIALLY_FILLED,
            AlpacaOrderStatusClass.CANCEL_PENDING,
            AlpacaOrderStatusClass.REPLACE_PENDING,
        }
        for order in orders
    ):
        return None
    entry_rows = tuple(
        order for order in plan_orders if order.client_order_id == exit.entry_client_order_id
    )
    if len(entry_rows) > 1:
        return None
    facts.entry_order = entry_rows[0] if entry_rows else None
    if facts.entry_order is not None and not _valid_entry_order(plan, facts.entry_order):
        return None

    position_rows = tuple(position for position in positions if position.symbol == plan.symbol)
    if len(position_rows) > 1:
        return None
    if position_rows:
        position = position_rows[0]
        if position.side is not AlpacaPositionSide.LONG:
            return None
        quantity = _whole(position.quantity)
        available = _whole(position.available_quantity)
        if quantity is None or available is None or available > quantity:
            return None
        facts.position_quantity = quantity
        facts.available_quantity = available

    fills_by_order: dict[str, list[AlpacaPaperFill]] = defaultdict(list)
    prior_fill_time: datetime | None = None
    fill_ids: set[str] = set()
    for fill in fills:
        if (
            fill.activity_id in fill_ids
            or not _aware(fill.transaction_at)
            or not plan.valid_from - _ORDER_LOOKBACK_PADDING <= fill.transaction_at <= now
        ):
            return None
        fill_ids.add(fill.activity_id)
        if prior_fill_time is not None and fill.transaction_at < prior_fill_time:
            return None
        prior_fill_time = fill.transaction_at
        fills_by_order[fill.broker_order_id].append(fill)

    classified: set[str] = set()
    if facts.entry_order is not None:
        classified.add(facts.entry_order.client_order_id)
        entry_fills = _validated_order_fills(
            facts.entry_order,
            fills_by_order.get(facts.entry_order.broker_order_id, []),
            expected_side=PaperOrderSide.BUY,
        )
        if entry_fills is None:
            return None
        facts.entry_fills = tuple(
            EntryFillFact(fill.activity_id, quantity, fill.price, fill.transaction_at)
            for fill, quantity in entry_fills
        )
        if any(fill.price > plan.maximum_entry for fill, _ in entry_fills):
            return None
        entry_status = _entry_status(facts.entry_order)
        if entry_status is None:
            return None
        facts.entry_status = entry_status
    elif exit.phase is not PaperExitPhase.AWAITING_ENTRY_TERMINAL:
        return None

    reduction_id = _first_reduction_id(plan, exit)
    full_id = exit.pending_command_id if exit.phase is PaperExitPhase.FULL_EXIT_PENDING else None
    historical_market = _restored_market_ids(exit)
    runner_id = (
        exit.pending_command_id if exit.phase in {
            PaperExitPhase.RUNNER_STOP_PENDING, PaperExitPhase.PROTECTION_RESTORE_PENDING,
        } else None
    )
    protective = tuple(
        order
        for order in plan_orders
        if order.side is PaperOrderSide.SELL
        and order.order_type == PaperOrderType.STOP.value
        and order.time_in_force == PaperTimeInForce.GTC.value
    )
    open_protective: list[AlpacaPaperOrder] = []
    stops: set[Decimal] = set()
    sell_filled = 0
    for order in protective:
        if not _valid_sell_order(order):
            return None
        classified.add(order.client_order_id)
        validated = _validated_order_fills(
            order,
            fills_by_order.get(order.broker_order_id, []),
            expected_side=PaperOrderSide.SELL,
        )
        if validated is None:
            return None
        filled = sum(quantity for _, quantity in validated)
        sell_filled += filled
        status_class = classify_order_status(order.status)
        if filled:
            facts.protective_triggered = True
        if order.client_order_id == runner_id:
            facts.runner_stop_client_id = runner_id
            facts.runner_stop_terminal = _terminal(order)
        if status_class in {
            AlpacaOrderStatusClass.WORKING,
            AlpacaOrderStatusClass.PARTIALLY_FILLED,
        }:
            quantity = _whole(order.quantity)
            assert quantity is not None
            remaining = quantity - filled
            facts.open_sell_quantity += remaining
            facts.protective_quantity += remaining
            open_protective.append(order)
            assert order.stop_price is not None
            stops.add(order.stop_price)
        elif status_class is AlpacaOrderStatusClass.FILLED:
            facts.protective_triggered = True
        elif status_class not in {
            AlpacaOrderStatusClass.TERMINAL_UNFILLED,
            AlpacaOrderStatusClass.REPLACED,
        }:
            return None
    if len(stops) > 1:
        return None
    facts.confirmed_stop = next(iter(stops), None)
    facts.open_protective_orders = tuple(open_protective)

    for order in plan_orders:
        if order.client_order_id in classified:
            continue
        if order.side is not PaperOrderSide.SELL or not _valid_sell_order(order):
            return None
        if order.order_type == PaperOrderType.MARKET.value and (
            order.client_order_id in {reduction_id, full_id}
            or order.client_order_id in historical_market
        ):
            if (
                order.time_in_force != PaperTimeInForce.DAY.value
                or order.limit_price is not None
                or order.stop_price is not None
            ):
                return None
            validated = _validated_order_fills(
                order,
                fills_by_order.get(order.broker_order_id, []),
                expected_side=PaperOrderSide.SELL,
            )
            if validated is None:
                return None
            filled = sum(quantity for _, quantity in validated)
            historical_kind = historical_market.get(order.client_order_id)
            if historical_kind is not None and (
                order.status not in {"rejected", "canceled", "expired"}
                or (historical_kind == PaperExitCommandKind.FIRST_REDUCTION.value
                    and filled > exit.first_reduction_filled_quantity)
            ):
                return None
            sell_filled += filled
            terminal = _terminal(order)
            if order.client_order_id == reduction_id:
                facts.first_reduction_client_id = reduction_id
                facts.first_reduction_filled = filled
                facts.first_reduction_terminal = terminal
                facts.first_reduction_submitted_at = _order_submitted_at(order)
            elif order.client_order_id == full_id:
                facts.full_exit_client_id = full_id
                facts.full_exit_terminal = terminal
                facts.full_exit_submitted_at = _order_submitted_at(order)
            elif historical_kind == PaperExitCommandKind.FIRST_REDUCTION.value:
                facts.first_reduction_filled += filled
            if classify_order_status(order.status) in {
                AlpacaOrderStatusClass.WORKING,
                AlpacaOrderStatusClass.PARTIALLY_FILLED,
            }:
                quantity = _whole(order.quantity)
                assert quantity is not None
                facts.open_sell_quantity += quantity - filled
                if order.client_order_id == full_id:
                    facts.full_exit_open_quantity = quantity - filled
                elif order.client_order_id == reduction_id:
                    facts.first_reduction_open_quantity = quantity - filled
            classified.add(order.client_order_id)
        else:
            return None

    entry_filled = sum(fill.quantity for fill in facts.entry_fills)
    if entry_filled - sell_filled != facts.position_quantity:
        return None
    if facts.available_quantity + facts.open_sell_quantity > facts.position_quantity:
        return None
    # Supervision journals every broker-returned order before deriving an exit.
    # Historical system orders are excluded only from current-plan arithmetic;
    # retaining them here proves their journal ownership and blocks manual orders.
    facts.recent_orders = orders
    plan_order_ids = {order.broker_order_id for order in plan_orders}
    facts.recent_fills = tuple(fill for fill in fills if fill.broker_order_id in plan_order_ids)
    return facts


def _current_plan_order_ids(plan: PaperTradePlan, exit: PaperExit) -> frozenset[str]:
    entry_id = client_order_id_for(f"paper-entry:{plan.decision_hash}")
    identities = {
        *_restored_market_ids(exit),
        entry_id,
        *(
            client_order_id_for(f"protect:{entry_id}:{filled}")
            for filled in range(1, plan.quantity + 1)
        ),
    }
    reduction_id = _first_reduction_id(plan, exit)
    if reduction_id is not None:
        identities.add(reduction_id)
    if exit.pending_command_id is not None:
        identities.add(exit.pending_command_id)
    return frozenset(identities)


def _restored_market_ids(exit: PaperExit) -> dict[str, str]:
    """Only exact durable command identities; never ignore arbitrary old sells."""
    market_kinds = {PaperExitCommandKind.FIRST_REDUCTION.value,
                    PaperExitCommandKind.TIME_EXIT.value, PaperExitCommandKind.EVENT_EXIT.value,
                    PaperExitCommandKind.EMERGENCY_EXIT.value}
    result = {record[3]: record[0] for record in exit.restored_actions
              if record[0] in market_kinds}
    context = exit.restore_context
    if context is not None and context.original_kind in market_kinds:
        assert context.original_kind is not None
        result[context.original_command_id] = context.original_kind
    return result


def _order_submitted_at(order: AlpacaPaperOrder) -> datetime | None:
    value = order.submitted_at
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if _aware(parsed) else None


def _validated_order_fills(
    order: AlpacaPaperOrder,
    fills: list[AlpacaPaperFill],
    *,
    expected_side: PaperOrderSide,
) -> list[tuple[AlpacaPaperFill, int]] | None:
    quantity = _whole(order.quantity)
    observed_filled = _whole(order.filled_quantity)
    if quantity is None or observed_filled is None or observed_filled > quantity:
        return None
    status_class = classify_order_status(order.status)
    if (
        status_class is AlpacaOrderStatusClass.FILLED
        and observed_filled != quantity
        or status_class is AlpacaOrderStatusClass.PARTIALLY_FILLED
        and not 0 < observed_filled < quantity
        or status_class is AlpacaOrderStatusClass.WORKING
        and observed_filled != 0
    ):
        return None
    result: list[tuple[AlpacaPaperFill, int]] = []
    cumulative = 0
    for fill in fills:
        fill_quantity = _whole(fill.quantity)
        if (
            fill.broker_order_id != order.broker_order_id
            or fill.symbol != order.symbol
            or fill.side is not expected_side
            or fill_quantity is None
            or fill.price <= 0
            or not fill.price.is_finite()
        ):
            return None
        cumulative += fill_quantity
        expected_fill_status = "filled" if cumulative == quantity else "partially_filled"
        if (
            fill.cumulative_quantity != Decimal(cumulative)
            or fill.leaves_quantity != Decimal(quantity - cumulative)
            or fill.order_status != expected_fill_status
        ):
            return None
        result.append((fill, fill_quantity))
    return result if cumulative == observed_filled else None


def _valid_entry_order(plan: PaperTradePlan, order: AlpacaPaperOrder) -> bool:
    return bool(
        order.client_order_id == client_order_id_for(f"paper-entry:{plan.decision_hash}")
        and order.symbol == plan.symbol
        and order.side is PaperOrderSide.BUY
        and order.order_type == PaperOrderType.LIMIT.value
        and order.time_in_force == PaperTimeInForce.DAY.value
        and order.quantity == Decimal(plan.quantity)
        and order.limit_price == plan.maximum_entry
        and order.stop_price is None
    )


def _valid_sell_order(order: AlpacaPaperOrder) -> bool:
    quantity = _whole(order.quantity)
    return bool(
        quantity is not None
        and order.side is PaperOrderSide.SELL
        and order.time_in_force in {PaperTimeInForce.DAY.value, PaperTimeInForce.GTC.value}
        and order.order_type in {PaperOrderType.MARKET.value, PaperOrderType.STOP.value}
        and (
            order.order_type != PaperOrderType.STOP.value
            or order.stop_price is not None
            and order.stop_price.is_finite()
            and order.stop_price > 0
            and order.limit_price is None
        )
    )


def _entry_status(order: AlpacaPaperOrder) -> EntryIntentStatus | None:
    status_class = classify_order_status(order.status)
    if status_class in {
        AlpacaOrderStatusClass.WORKING,
        AlpacaOrderStatusClass.PARTIALLY_FILLED,
        AlpacaOrderStatusClass.CANCEL_PENDING,
        AlpacaOrderStatusClass.REPLACE_PENDING,
    }:
        return EntryIntentStatus.WORKING
    if status_class is AlpacaOrderStatusClass.FILLED:
        return EntryIntentStatus.FILLED
    normalized = order.status.strip().lower()
    if normalized == "canceled":
        return EntryIntentStatus.CANCELED
    if normalized == "expired":
        return EntryIntentStatus.EXPIRED
    return None


def _terminal(order: AlpacaPaperOrder) -> bool:
    return classify_order_status(order.status) in {
        AlpacaOrderStatusClass.FILLED,
        AlpacaOrderStatusClass.TERMINAL_UNFILLED,
        AlpacaOrderStatusClass.REPLACED,
    }


def _first_reduction_id(plan: PaperTradePlan, exit: PaperExit) -> str | None:
    quantity = exit.first_reduction_quantity
    if quantity is None:
        return None
    key = ":".join(
        (
            "paper-exit",
            plan.decision_hash,
            PaperExitCommandKind.FIRST_REDUCTION.value,
            str(quantity),
            str(quantity),
            "none",
        )
    )
    generations = sum(r[0] == PaperExitCommandKind.FIRST_REDUCTION.value
                      for r in exit.restored_actions)
    if 0 < exit.first_reduction_filled_quantity < quantity:
        generations -= 1  # Partial-fill review continues to inspect the actual failed attempt.
    if generations > 0:
        key += ":retry1"
    return client_order_id_for(key)


def _exit_quote_is_current(
    snapshot: AlpacaActivationSnapshot | AlpacaExitSnapshot, symbol: str, now: datetime,
) -> bool:
    return bool(
        snapshot.symbol == symbol and snapshot.feed in {"iex", "sip"}
        and snapshot.bid.is_finite() and snapshot.ask.is_finite()
        and snapshot.bid > 0 and snapshot.ask > snapshot.bid
        and all(isinstance(v, str) and bool(v) and v.isascii() for v in snapshot.quote_conditions)
        and _aware(snapshot.quote_at)
        and timedelta(0) <= now - snapshot.quote_at <= _MARKET_MAX_AGE
    )


def _quote_priced[S: (AlpacaActivationSnapshot, AlpacaExitSnapshot)](market: S, now: datetime) -> S:
    """Use the fresh quote midpoint as the reference price for a sparse last trade.

    Owner decision 2 (2026-09-27): quote age <= 5s is the only order-time market
    freshness gate. A stale or missing IEX/SIP last trade no longer makes exit
    facts incomplete when the quote is fresh. The substituted print carries the
    quote's own source timestamp, never a receipt time, and no trade conditions.

    The midpoint is used only under the entry side's executable-quality spread
    bound (<= 0.25% of mid). A wider quote substitutes the bid instead: the
    price a reduce-only market sell could actually get, so a first-target or
    partial-profit trigger cannot fire on a midpoint nothing traded at. The
    market stays current, so stop/protection handling is unchanged.
    """
    if (
        _exit_trade_is_current(market, now)
        or not _exit_quote_is_current(market, market.symbol, now)
    ):
        return market
    reference = (
        stale_data.quote_midpoint(market.bid, market.ask)
        if stale_data.quote_spread_ok(market.bid, market.ask)
        else market.bid
    )
    return replace(
        market,
        last_trade=reference,
        trade_at=market.quote_at,
        trade_conditions=(),
    )


def _exit_trade_is_current(
    snapshot: AlpacaActivationSnapshot | AlpacaExitSnapshot, now: datetime,
) -> bool:
    return bool(
        snapshot.last_trade is not None and snapshot.last_trade.is_finite()
        and snapshot.last_trade > 0 and snapshot.trade_at is not None
        and _aware(snapshot.trade_at)
        and timedelta(0) <= now - snapshot.trade_at <= _MARKET_MAX_AGE
        and all(isinstance(v, str) and bool(v) and v.isascii() for v in snapshot.trade_conditions)
    )


def _market_is_current(snapshot: AlpacaActivationSnapshot, symbol: str, now: datetime) -> bool:
    return _quote_is_current(snapshot, symbol, now) and (
        timedelta(0) <= now - snapshot.trade_at <= _MARKET_MAX_AGE
    )


def _quote_is_current(
    snapshot: AlpacaActivationSnapshot, symbol: str, now: datetime, *, reporting_only: bool = False,
) -> bool:
    conditions = (*snapshot.quote_conditions, *snapshot.trade_conditions)
    return bool(
        snapshot.symbol == symbol
        and snapshot.feed in {"iex", "sip"}
        and snapshot.bid.is_finite()
        and snapshot.ask.is_finite()
        and snapshot.last_trade.is_finite()
        and snapshot.bid > 0
        and snapshot.ask > snapshot.bid
        and snapshot.last_trade > 0
        and all(isinstance(value, str) and bool(value) and value.isascii() for value in conditions)
        and all(_aware(value) for value in (snapshot.quote_at, snapshot.trade_at))
        and timedelta(0) <= now - snapshot.quote_at <= _MARKET_MAX_AGE
        and timedelta(0) <= now - snapshot.trade_at
        and (reporting_only or now - snapshot.trade_at <= timedelta(seconds=60))
    )


def _calendar_start(plan: PaperTradePlan, fills: tuple[EntryFillFact, ...], now: datetime) -> date:
    if fills:
        return fills[0].filled_at.astimezone(_NEW_YORK).date()
    return max(
        plan.valid_from.astimezone(_NEW_YORK).date(),
        now.astimezone(_NEW_YORK).date() - timedelta(days=30),
    )


def _regular_session_open(sessions: tuple[MarketSession, ...], now: datetime) -> bool:
    return any(session.open_at <= now < session.close_at for session in sessions)


def _slow_facts_expiry(sessions: tuple[MarketSession, ...], now: datetime) -> datetime:
    candidates = [now + _SLOW_FACT_MAX_AGE]
    event_boundary = datetime.combine(
        now.astimezone(_NEW_YORK).date(),
        time(15, 45),
        tzinfo=_NEW_YORK,
    )
    if event_boundary > now:
        candidates.append(event_boundary)
    candidates.extend(
        session.close_at + timedelta(minutes=20)
        for session in sessions
        if session.close_at + timedelta(minutes=20) > now
    )
    return min(candidates)


def _slow_facts_expiry_sources(
    sessions: tuple[MarketSession, ...], now: datetime,
) -> tuple[str, ...]:
    expiry = _slow_facts_expiry(sessions, now)
    candidates = [("BOUND_SLOW_TTL", now + _SLOW_FACT_MAX_AGE),
                  ("BOUND_EVENT_CUTOFF", now.astimezone(_NEW_YORK).replace(
                      hour=15, minute=45, second=0, microsecond=0))]
    candidates.extend(("BOUND_POST_CLOSE", session.close_at + timedelta(minutes=20))
                      for session in sessions)
    return tuple(dict.fromkeys(source for source, value in candidates if value == expiry))


def _holding_day(
    sessions: tuple[MarketSession, ...], fills: tuple[EntryFillFact, ...], now: datetime
) -> int | None:
    if not fills:
        return 0
    entry_date = fills[0].filled_at.astimezone(_NEW_YORK).date()
    today = now.astimezone(_NEW_YORK).date()
    dates = tuple(session.session_date for session in sessions)
    if entry_date not in dates:
        return None
    return sum(entry_date <= session_date <= today for session_date in dates)


def _complete_close_history(
    events: MassiveClient,
    symbol: str,
    sessions: tuple[MarketSession, ...],
    fills: tuple[EntryFillFact, ...],
    now: datetime,
) -> tuple[Decimal | None, datetime | None, tuple[Decimal, ...], datetime | None]:
    if not fills:
        return None, None, (), None
    entry_date = fills[0].filled_at.astimezone(_NEW_YORK).date()
    complete = tuple(
        session
        for session in sessions
        if session.session_date >= entry_date and session.close_at + timedelta(minutes=20) <= now
    )
    if not complete:
        return None, None, (), None
    response = events.daily_bars_response(
        symbol,
        complete[0].session_date,
        complete[-1].session_date,
    )
    if response.symbol != symbol:
        return None, None, (), None
    normalized = normalize_massive_daily_bars(
        response,
        expected_sessions=complete,
        ingested_at=now,
    )
    highest = max(item.bar.close for item in normalized)
    latest_high = max(
        (item for item in normalized if item.bar.close == highest),
        key=lambda item: item.bar.session,
    )
    session = next(value for value in complete if value.session_date == latest_high.bar.session)
    ordered = sorted(normalized, key=lambda item: item.bar.session)
    closes = tuple(item.bar.close for item in ordered[-6:]) if len(ordered) >= 6 else ()
    return highest, session.close_at, closes, complete[-1].close_at if closes else None


def _complete_close_through(
    sessions: tuple[MarketSession, ...], fills: tuple[EntryFillFact, ...], now: datetime,
) -> datetime | None:
    """Latest completed session the highest close covers (W-04 freshness proof).

    `_complete_close_history` normalizes bars against exactly these sessions and
    fails otherwise, so a returned highest close covers through this close.
    """
    if not fills:
        return None
    entry_date = fills[0].filled_at.astimezone(_NEW_YORK).date()
    complete = [
        s.close_at for s in sessions
        if s.session_date >= entry_date and s.close_at + timedelta(minutes=20) <= now
    ]
    return max(complete) if complete else None


def _expected_complete_close(sessions: tuple[MarketSession, ...], now: datetime) -> datetime | None:
    complete = [s.close_at for s in sessions if s.close_at + timedelta(minutes=20) <= now]
    return max(complete) if complete else None


def _slow_time_exit_due(
    plan: PaperTradePlan, exit: PaperExit, broker: _BrokerFacts, slow: _SlowFacts,
    holding_day: int, now: datetime,
) -> bool:
    entry, risk = exit.actual_entry, exit.initial_risk
    if entry is None and broker.entry_fills:
        entry, risk, _ = _entry_metrics(plan, broker.entry_fills)
    current = slow.refreshed_at <= now < slow.expires_at
    return time_exit_due(
        policy=plan.exit_lifecycle.exit_policy, holding_day=holding_day, observed_at=now,
        entry=entry, initial_risk=risk,
        closes=slow.completed_closes if current else (),
        complete_at=slow.completed_closes_at if current else None,
        expected_complete_at=slow.completed_closes_expected_at,
        session_close_at=next((s.close_at for s in slow.sessions
                              if s.open_at <= now < s.close_at), None),
    )


class MandatoryExitProfileSource(Protocol):
    def ticker_profile(self, symbol: str, *, as_of: date) -> MassiveTickerProfile: ...


class MandatoryExitEarningsSource(Protocol):
    def earnings_events(
        self, symbol: str, *, start: date, end: date
    ) -> tuple[AlphaVantageEarningsEvent, ...]: ...


def mandatory_event_exit_from_providers(
    profiles: MandatoryExitProfileSource,
    earnings: MandatoryExitEarningsSource,
    symbol: str,
    sessions: tuple[MarketSession, ...],
    now: datetime,
) -> bool | None:
    """Resolve the deterministic mandatory-exit predicate from typed providers."""
    today = now.astimezone(_NEW_YORK).date()
    profile = profiles.ticker_profile(symbol, as_of=today)
    if (
        profile.symbol != symbol
        or not profile.active
        or profile.market != "stocks"
        or profile.locale != "us"
        or profile.currency != "USD"
    ):
        return None
    if profile.ticker_type is MassiveTickerType.ETF:
        return False
    upcoming = earnings.earnings_events(
        symbol,
        start=today,
        end=today + timedelta(days=_EVENT_LOOKAHEAD_DAYS),
    )
    for event in upcoming:
        if event.symbol != symbol:
            return None
    if not upcoming:
        return False
    session_dates = tuple(session.session_date for session in sessions)
    deadlines: list[date] = []
    for event in upcoming:
        prior = tuple(value for value in session_dates if value < event.report_date)
        if event.report_date == today:
            deadlines.append(today)
        elif not prior:
            return None
        else:
            deadlines.append(prior[-1])
    deadline = min(deadlines)
    current_time = now.astimezone(_NEW_YORK).time()
    return today > deadline or (today == deadline and current_time >= time(15, 45))


def _whole(value: Decimal) -> int | None:
    if not value.is_finite() or value < 0 or value != value.to_integral_value():
        return None
    return int(value)


def _local_identity_valid(plan: PaperTradePlan, exit: PaperExit, now: datetime) -> bool:
    return bool(
        _aware(now)
        and plan.portfolio == "CHAMPION_PAPER"
        and plan.side == "BUY_LONG"
        and exit.setup_key == plan.setup_key
        and exit.plan_decision_hash == plan.decision_hash
        and exit.symbol == plan.symbol
        and exit.entry_client_order_id == client_order_id_for(f"paper-entry:{plan.decision_hash}")
    )


def _aware(value: datetime) -> bool:
    return value.tzinfo is not None and value.utcoffset() is not None
