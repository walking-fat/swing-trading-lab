"""Self-financing core+satellite research portfolio (ledger N-03, M-04).

Pure reconstruction, no database. The primary Paper comparison under N-03 is a
separately reconstructed, self-financing, daily marked portfolio that holds the
sleeve's positions and QQQ (the core) together without ever exceeding equity.
The identical funding algorithm is used for B0 and every variant; the inputs
(W-05 supplies them from Shadow evidence) are a session calendar, QQQ
total-return levels, the P-01 cash-proxy daily factors (DTB3 accrual) and the
sleeve's dated fills plus daily marks per open position.

Funding algorithm (one pass per session close, in this order):

1. Accrual: all cash (settled and pending) is multiplied by the session's
   cash-proxy factor (cash held from the previous close to this close).
2. Settlement: pending cash due on or before this session becomes settled.
   Settlement is T+1: cash from any sale on session t is usable from t+1.
3. Sleeve fills of this session, in input order. A BUY spends settled cash only
   (quantity x price x 1.001); when settled cash is short the entry is reduced
   to what settled cash funds and a FUNDING_SHORTFALL event is recorded. Cash
   is never borrowed, and spent cash cannot fund a second position. A SELL
   reduces the research quantity in the same proportion as the Shadow
   quantity and its proceeds (x 0.999) settle on the next session.
4. Funding for the next session: the next session's BUY fills need
   sum(quantity x funding price x 1.001). If cash available then (settled now
   plus pending due by then) is short, QQQ is sold at this close for the gap
   (proceeds settle next session). Otherwise the surplus settled cash is
   reinvested in QQQ at this close, so sleeve exit cash returns to QQQ at the
   close of the session it settles. On the first session this buys the
   initial core: the whole equity less the next session's entries.
5. Mark: equity = settled + pending cash + QQQ units x level + research
   quantity x mark for every open position; QQQ plus sleeve never exceed
   equity (checked, never assumed).

Costs are 0.10 % per side on every equity transaction, QQQ churn included.
Interpretation note: the funding sale for an entry filled on session t is made
at the close of t-1, when the Shadow plan (quantity and limit) is already known.
``SleeveFill.funding_price`` lets W-05 size it from the plan's limit price; it
defaults to the fill price. This simulated rotating core is research evidence,
not a claim that the owner's no-core-sales manual portfolio can execute it.

Diagnostics kept alongside (N-03): the same-flow total-return QQQ comparator,
the legacy D1a synthetic curve (docs/19 D1a) and the exposure-matched QQQ/cash
curve.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from enum import StrEnum

COST_PER_SIDE = Decimal("0.001")
D1A_CHURN_RATE = Decimal("0.0002")
SETTLEMENT_SESSIONS = 1

AVAILABLE = "AVAILABLE"
UNAVAILABLE = "UNAVAILABLE"

ZERO = Decimal("0")
ONE = Decimal("1")


class FillSide(StrEnum):
    BUY = "BUY"
    SELL = "SELL"


class EventKind(StrEnum):
    QQQ_BUY = "QQQ_BUY"
    QQQ_SELL = "QQQ_SELL"
    SLEEVE_BUY = "SLEEVE_BUY"
    SLEEVE_SELL = "SLEEVE_SELL"
    FUNDING_SHORTFALL = "FUNDING_SHORTFALL"


@dataclass(frozen=True, slots=True)
class SleeveFill:
    """One Shadow fill at its raw price; this module applies the 0.10 % cost."""

    session: date
    position_id: str
    side: FillSide
    quantity: Decimal
    price: Decimal
    # BUY only: price used to size the previous close's funding sale (the plan's
    # limit). Defaults to the fill price.
    funding_price: Decimal | None = None


@dataclass(frozen=True, slots=True)
class CoreSatelliteInputs:
    calendar: tuple[date, ...]
    qqq_levels: Mapping[date, Decimal | None]
    # Factor for cash held from the previous session's close to this close
    # (1 + DTB3/100 x calendar days/365, P-01). Not read for calendar[0].
    cash_factors: Mapping[date, Decimal | None]
    fills: tuple[SleeveFill, ...]
    # Close mark per open position id, per session.
    marks: Mapping[date, Mapping[str, Decimal]]
    initial_equity: Decimal


@dataclass(frozen=True, slots=True)
class FundingEvent:
    session: date
    kind: EventKind
    position_id: str | None
    quantity: Decimal  # units of QQQ or sleeve quantity (research quantity)
    price: Decimal
    notional: Decimal
    cost: Decimal
    # Cash credits only: the session from which the proceeds are usable.
    settles_on: date | None = None
    # FUNDING_SHORTFALL only: cash that the entry needed but did not get.
    unfunded_cash: Decimal = ZERO


@dataclass(frozen=True, slots=True)
class DailyMark:
    session: date
    settled_cash: Decimal
    pending_cash: Decimal
    qqq_units: Decimal
    qqq_value: Decimal
    sleeve_value: Decimal

    @property
    def equity(self) -> Decimal:
        return self.settled_cash + self.pending_cash + self.qqq_value + self.sleeve_value


class FundingInvariantError(RuntimeError):
    """The reconstruction held more than its equity (a funding bug, never data)."""


def check_funding_invariant(mark: DailyMark) -> None:
    """Sleeve plus QQQ never exceed equity: no negative cash, no negative holdings."""
    if (
        mark.settled_cash < 0
        or mark.pending_cash < 0
        or mark.qqq_units < 0
        or mark.sleeve_value < 0
        or mark.qqq_value + mark.sleeve_value > mark.equity
    ):
        raise FundingInvariantError(f"Core+satellite holdings exceed equity on {mark.session}.")


@dataclass(frozen=True, slots=True)
class CoreSatelliteResult:
    status: str
    marks: tuple[DailyMark, ...]
    events: tuple[FundingEvent, ...]
    # (session, what) pairs that made the curve UNAVAILABLE.
    missing: tuple[tuple[date, str], ...] = ()

    def curve(self) -> dict[date, Decimal | None]:
        """Wealth per calendar session; empty unless AVAILABLE."""
        if self.status != AVAILABLE:
            return {}
        return {mark.session: mark.equity for mark in self.marks}

    def costs(self, *kinds: EventKind) -> Decimal:
        selected = set(kinds) or set(EventKind)
        return sum((event.cost for event in self.events if event.kind in selected), ZERO)

    @property
    def funding_shortfalls(self) -> tuple[FundingEvent, ...]:
        return tuple(
            event for event in self.events if event.kind is EventKind.FUNDING_SHORTFALL
        )


def _positive(value: Decimal | None) -> bool:
    return value is not None and value.is_finite() and value > 0


def _validate(inputs: CoreSatelliteInputs) -> list[tuple[date, str]]:
    calendar = inputs.calendar
    if not calendar:
        raise ValueError("Calendar is empty.")
    if any(later <= earlier for earlier, later in zip(calendar, calendar[1:], strict=False)):
        raise ValueError("Calendar must be strictly increasing.")
    if not _positive(inputs.initial_equity):
        raise ValueError("Initial equity must be finite and positive.")
    sessions = set(calendar)
    for fill in inputs.fills:
        if fill.session not in sessions:
            raise ValueError(f"Fill {fill.position_id} is dated off the calendar.")
        if not (_positive(fill.quantity) and _positive(fill.price)):
            raise ValueError(f"Fill {fill.position_id} needs a positive quantity and price.")
        if fill.funding_price is not None and not _positive(fill.funding_price):
            raise ValueError(f"Fill {fill.position_id} funding price must be positive.")
    missing: list[tuple[date, str]] = []
    for index, session in enumerate(calendar):
        if not _positive(inputs.qqq_levels.get(session)):
            missing.append((session, "QQQ_LEVEL"))
        if index and not _positive(inputs.cash_factors.get(session)):
            missing.append((session, "CASH_FACTOR"))
    return missing


def reconstruct_core_satellite(inputs: CoreSatelliteInputs) -> CoreSatelliteResult:
    """Run the N-03 funding algorithm over the calendar (module docstring)."""
    missing = _validate(inputs)
    if missing:
        return CoreSatelliteResult(status=UNAVAILABLE, marks=(), events=(), missing=tuple(missing))
    calendar = inputs.calendar
    fills_by_session: dict[date, list[SleeveFill]] = defaultdict(list)
    for fill in inputs.fills:
        fills_by_session[fill.session].append(fill)
    buy_rate, sell_rate = ONE + COST_PER_SIDE, ONE - COST_PER_SIDE

    settled = inputs.initial_equity
    pending: list[tuple[int, Decimal]] = []  # (settlement session index, amount)
    qqq_units = ZERO
    shadow_quantity: dict[str, Decimal] = {}
    research_quantity: dict[str, Decimal] = {}
    events: list[FundingEvent] = []
    marks: list[DailyMark] = []

    for index, session in enumerate(calendar):
        level = inputs.qqq_levels[session]
        assert level is not None  # validated
        # 1. Accrual from the previous close.
        if index:
            factor = inputs.cash_factors[session]
            assert factor is not None  # validated
            settled *= factor
            pending = [(due, amount * factor) for due, amount in pending]
        # 2. T+1 settlement.
        settled += sum((amount for due, amount in pending if due <= index), ZERO)
        pending = [(due, amount) for due, amount in pending if due > index]
        settles_on = calendar[index + 1] if index + 1 < len(calendar) else None
        # 3. Sleeve fills.
        for fill in fills_by_session.get(session, ()):
            if fill.side is FillSide.BUY:
                required = fill.quantity * fill.price * buy_rate
                funded_quantity = fill.quantity
                if settled < required:
                    funded_quantity = settled / (fill.price * buy_rate)
                    events.append(FundingEvent(
                        session=session, kind=EventKind.FUNDING_SHORTFALL,
                        position_id=fill.position_id, quantity=fill.quantity - funded_quantity,
                        price=fill.price, notional=ZERO, cost=ZERO,
                        unfunded_cash=required - settled,
                    ))
                shadow_quantity[fill.position_id] = (
                    shadow_quantity.get(fill.position_id, ZERO) + fill.quantity
                )
                research_quantity[fill.position_id] = (
                    research_quantity.get(fill.position_id, ZERO) + funded_quantity
                )
                if funded_quantity > 0:
                    notional = funded_quantity * fill.price
                    cost = notional * COST_PER_SIDE
                    settled = max(settled - notional - cost, ZERO)
                    events.append(FundingEvent(
                        session=session, kind=EventKind.SLEEVE_BUY,
                        position_id=fill.position_id, quantity=funded_quantity,
                        price=fill.price, notional=notional, cost=cost,
                    ))
            else:
                held = shadow_quantity.get(fill.position_id, ZERO)
                if fill.quantity > held:
                    raise ValueError(f"Sell of {fill.position_id} exceeds the Shadow position.")
                sold = research_quantity[fill.position_id] * fill.quantity / held
                shadow_quantity[fill.position_id] = held - fill.quantity
                research_quantity[fill.position_id] -= sold
                if not shadow_quantity[fill.position_id]:
                    del shadow_quantity[fill.position_id]
                    del research_quantity[fill.position_id]
                if sold > 0:
                    notional = sold * fill.price
                    cost = notional * COST_PER_SIDE
                    if settles_on is None:
                        settled += notional - cost  # the calendar ends: count it as cash.
                    else:
                        pending.append((index + SETTLEMENT_SESSIONS, notional - cost))
                    events.append(FundingEvent(
                        session=session, kind=EventKind.SLEEVE_SELL,
                        position_id=fill.position_id, quantity=sold, price=fill.price,
                        notional=notional, cost=cost, settles_on=settles_on,
                    ))
        # 4. Core trade for the next session's entries.
        need = ZERO
        if settles_on is not None:
            need = sum(
                (
                    fill.quantity * (fill.funding_price or fill.price) * buy_rate
                    for fill in fills_by_session.get(settles_on, ())
                    if fill.side is FillSide.BUY
                ),
                ZERO,
            )
        available_next = settled + sum((amount for _, amount in pending), ZERO)
        if available_next < need:
            notional = (need - available_next) / sell_rate
            units = notional / level
            if units >= qqq_units:  # the core is exhausted; the entry will be short.
                units, notional = qqq_units, qqq_units * level
            if units > 0:
                qqq_units -= units
                cost = notional * COST_PER_SIDE
                assert settles_on is not None  # need > 0 only before the last session
                pending.append((index + SETTLEMENT_SESSIONS, notional - cost))
                events.append(FundingEvent(
                    session=session, kind=EventKind.QQQ_SELL, position_id=None,
                    quantity=units, price=level, notional=notional, cost=cost,
                    settles_on=settles_on,
                ))
        else:
            spend = min(available_next - need, settled)
            if spend > 0:
                notional = spend / buy_rate
                units = notional / level
                qqq_units += units
                settled -= spend
                events.append(FundingEvent(
                    session=session, kind=EventKind.QQQ_BUY, position_id=None,
                    quantity=units, price=level, notional=notional, cost=spend - notional,
                ))
        # 5. Mark.
        session_marks = inputs.marks.get(session, {})
        sleeve_value = ZERO
        unmarked = []
        for position_id, quantity in research_quantity.items():
            if not quantity:
                continue  # wholly unfunded entry: nothing held to mark.
            mark = session_marks.get(position_id)
            if not _positive(mark):
                unmarked.append((session, f"MARK:{position_id}"))
                continue
            assert mark is not None
            sleeve_value += quantity * mark
        if unmarked:
            return CoreSatelliteResult(
                status=UNAVAILABLE, marks=tuple(marks), events=tuple(events),
                missing=tuple(unmarked),
            )
        daily = DailyMark(
            session=session,
            settled_cash=settled,
            pending_cash=sum((amount for _, amount in pending), ZERO),
            qqq_units=qqq_units,
            qqq_value=qqq_units * level,
            sleeve_value=sleeve_value,
        )
        check_funding_invariant(daily)
        marks.append(daily)
    return CoreSatelliteResult(status=AVAILABLE, marks=tuple(marks), events=tuple(events))


@dataclass(frozen=True, slots=True)
class CurveResult:
    status: str
    curve: dict[date, Decimal | None]
    missing: tuple[tuple[date, str], ...] = ()


def _qqq_returns(
    calendar: Sequence[date], qqq_levels: Mapping[date, Decimal | None],
) -> list[tuple[date, str]]:
    return [(day, "QQQ_LEVEL") for day in calendar if not _positive(qqq_levels.get(day))]


def qqq_comparator_curve(
    calendar: Sequence[date],
    qqq_levels: Mapping[date, Decimal | None],
    initial_equity: Decimal,
) -> CurveResult:
    """Same-flow total-return QQQ: buy at the first close (0.10 %), hold, no trades."""
    missing = _qqq_returns(calendar, qqq_levels)
    if missing or not calendar:
        return CurveResult(status=UNAVAILABLE, curve={}, missing=tuple(missing))
    first = qqq_levels[calendar[0]]
    assert first is not None
    units = initial_equity / (ONE + COST_PER_SIDE) / first
    curve: dict[date, Decimal | None] = {}
    for day in calendar:
        level = qqq_levels[day]
        assert level is not None
        curve[day] = units * level
    return CurveResult(status=AVAILABLE, curve=curve)


def d1a_synthetic_curve(
    calendar: Sequence[date],
    qqq_levels: Mapping[date, Decimal | None],
    sleeve_pnl: Mapping[date, Decimal | None],
    sleeve_notional: Mapping[date, Decimal | None],
    initial_equity: Decimal,
) -> CurveResult:
    """Legacy docs/19 D1a diagnostic: idle equity x QQQ return + sleeve P&L - 0.02 % churn.

    W_t = W_t-1 + (W_t-1 - N_t-1) x r_QQQ,t + pnl_t - 0.0002 x |N_t - N_t-1|, with
    N the sleeve's gross notional at each close (N before calendar[0] is 0) and
    pnl the sleeve's daily realized plus open mark-to-market P&L.
    """
    missing = _qqq_returns(calendar, qqq_levels)
    for day in calendar:
        if sleeve_notional.get(day) is None:
            missing.append((day, "SLEEVE_NOTIONAL"))
        if day != calendar[0] and sleeve_pnl.get(day) is None:
            missing.append((day, "SLEEVE_PNL"))
    if missing or not calendar:
        return CurveResult(status=UNAVAILABLE, curve={}, missing=tuple(missing))
    first_notional = sleeve_notional[calendar[0]]
    assert first_notional is not None
    wealth = initial_equity - D1A_CHURN_RATE * abs(first_notional)
    curve: dict[date, Decimal | None] = {calendar[0]: wealth}
    for previous, day in zip(calendar, calendar[1:], strict=False):
        level_prev, level, pnl = qqq_levels[previous], qqq_levels[day], sleeve_pnl[day]
        notional_prev, notional = sleeve_notional[previous], sleeve_notional[day]
        assert level_prev is not None and level is not None and pnl is not None
        assert notional_prev is not None and notional is not None
        wealth = (
            wealth
            + (wealth - notional_prev) * (level / level_prev - ONE)
            + pnl
            - D1A_CHURN_RATE * abs(notional - notional_prev)
        )
        curve[day] = wealth
    return CurveResult(status=AVAILABLE, curve=curve)


def exposure_matched_curve(
    calendar: Sequence[date],
    qqq_levels: Mapping[date, Decimal | None],
    cash_factors: Mapping[date, Decimal | None],
    exposure: Mapping[date, Decimal | None],
    initial_equity: Decimal,
) -> CurveResult:
    """Diagnostic: QQQ/cash mix holding the sleeve's exposure fraction at each prior close.

    W_t = W_t-1 x (1 + e_t-1 x r_QQQ,t + (1 - e_t-1) x (cash factor_t - 1)), no costs.
    It separates skill from exposure (M-04); it is not a capital comparator.
    """
    missing = _qqq_returns(calendar, qqq_levels)
    for index, day in enumerate(calendar):
        value = exposure.get(day)
        if value is None or not value.is_finite() or not ZERO <= value <= ONE:
            missing.append((day, "EXPOSURE"))
        if index and not _positive(cash_factors.get(day)):
            missing.append((day, "CASH_FACTOR"))
    if missing or not calendar:
        return CurveResult(status=UNAVAILABLE, curve={}, missing=tuple(missing))
    wealth = initial_equity
    curve: dict[date, Decimal | None] = {calendar[0]: wealth}
    for previous, day in zip(calendar, calendar[1:], strict=False):
        weight, level_prev, level = exposure[previous], qqq_levels[previous], qqq_levels[day]
        factor = cash_factors[day]
        assert weight is not None and level_prev is not None and level is not None
        assert factor is not None
        wealth *= ONE + weight * (level / level_prev - ONE) + (ONE - weight) * (factor - ONE)
        curve[day] = wealth
    return CurveResult(status=AVAILABLE, curve=curve)
