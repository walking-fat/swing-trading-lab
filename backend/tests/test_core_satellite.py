"""Self-financing core+satellite reconstruction (N-03, W-06): hand-computed fixtures."""

from datetime import date, timedelta
from decimal import Decimal as D

import pytest

from swing_trading_assistant.strategy import core_satellite as cs
from swing_trading_assistant.strategy.core_satellite import (
    CoreSatelliteInputs,
    EventKind,
    FillSide,
    SleeveFill,
)

TOLERANCE = D("1e-18")


def _calendar(count: int) -> tuple[date, ...]:
    start = date(2026, 1, 5)
    return tuple(start + timedelta(days=offset) for offset in range(count))


def _close(actual: D, expected: D) -> bool:
    return abs(actual - expected) <= TOLERANCE


DAYS = _calendar(10)
LEVELS = dict(zip(DAYS, map(D, ("100", "101", "102", "100", "99", "100", "102", "103",
                                "104", "105")), strict=True))
FACTORS = {day: D("1.0001") for day in DAYS[1:]}


def _ten_day_inputs(**overrides: object) -> CoreSatelliteInputs:
    values: dict[str, object] = {
        "calendar": DAYS,
        "qqq_levels": LEVELS,
        "cash_factors": FACTORS,
        "fills": (
            SleeveFill(DAYS[2], "A", FillSide.BUY, D("100"), D("50")),
            SleeveFill(DAYS[5], "A", FillSide.SELL, D("100"), D("54")),
            SleeveFill(DAYS[6], "B", FillSide.BUY, D("200"), D("100")),
        ),
        "marks": {
            DAYS[2]: {"A": D("51")}, DAYS[3]: {"A": D("52")}, DAYS[4]: {"A": D("53")},
            DAYS[6]: {"B": D("101")}, DAYS[7]: {"B": D("99")}, DAYS[8]: {"B": D("100")},
            DAYS[9]: {"B": D("102")},
        },
        "initial_equity": D("100000"),
    }
    values.update(overrides)
    return CoreSatelliteInputs(**values)  # type: ignore[arg-type]


def test_ten_day_fixture_matches_hand_computation() -> None:
    result = cs.reconstruct_core_satellite(_ten_day_inputs())
    assert result.status == cs.AVAILABLE
    equity = [mark.equity for mark in result.marks]

    # Day 0: no entry tomorrow, so all 100,000 buys QQQ at 100, paying 0.10 %.
    n0 = D("100000") / D("1.001")
    units = n0 / 100
    assert _close(equity[0], n0)
    # Day 1: tomorrow's A entry needs 100 x 50 x 1.001 = 5,005 settled on day 2;
    # sell QQQ at 101 for 5,005 / 0.999, proceeds pending until day 2.
    s1 = D("5005") / D("0.999")
    units -= s1 / 101
    assert _close(equity[1], D("5005") + units * 101)
    # Day 2: pending 5,005 accrues one day (x 1.0001) = 5,005.5005 and settles;
    # A costs 5,005 (5,000 + 5); the 0.5005 left is reinvested: 0.5 at 102 + 0.0005 cost.
    units += D("0.5") / 102
    assert _close(equity[2], units * 102 + 100 * D("51"))
    assert _close(equity[3], units * 100 + 100 * D("52"))
    assert _close(equity[4], units * 99 + 100 * D("53"))
    # Day 5: A sells 100 x 54 = 5,400 less 5.40 -> 5,394.60 pending to day 6. Tomorrow's
    # B needs 200 x 100 x 1.001 = 20,020, so QQQ at 100 is sold for the 14,625.40 gap.
    s5 = D("14625.4") / D("0.999")
    units -= s5 / 100
    assert _close(equity[5], D("20020") + units * 100)
    # Day 6: pending 20,020 x 1.0001 = 20,022.002 settles; B costs 20,020; the 2.002
    # left buys 2 of QQQ at 102 (+ 0.002 cost).
    units += D("2") / 102
    assert _close(equity[6], units * 102 + 200 * D("101"))
    assert _close(equity[7], units * 103 + 200 * D("99"))
    assert _close(equity[8], units * 104 + 200 * D("100"))
    assert _close(equity[9], units * 105 + 200 * D("102"))
    # Independent cents check: units 803.0210494... x 105 + 20,400.
    assert equity[9].quantize(D("0.01")) == D("104717.21")

    costs = {
        EventKind.QQQ_BUY: (D("100000") - n0) + D("0.0005") + D("0.002"),
        EventKind.QQQ_SELL: (s1 + s5) * D("0.001"),
        EventKind.SLEEVE_BUY: D("5") + D("20"),
        EventKind.SLEEVE_SELL: D("5.4"),
    }
    for kind, expected in costs.items():
        assert _close(result.costs(kind), expected), kind
    # Core churn is charged: QQQ costs are part of the total.
    assert _close(result.costs(), sum(costs.values(), D("0")))
    assert result.funding_shortfalls == ()

    qqq_sales = [event for event in result.events if event.kind is EventKind.QQQ_SELL]
    assert [(event.session, event.settles_on) for event in qqq_sales] == [
        (DAYS[1], DAYS[2]), (DAYS[5], DAYS[6]),
    ]
    curve = result.curve()
    assert list(curve) == list(DAYS)
    assert curve[DAYS[9]] == equity[9]


def test_holdings_never_exceed_equity_and_invariant_check_raises() -> None:
    result = cs.reconstruct_core_satellite(_ten_day_inputs())
    for mark in result.marks:
        assert mark.qqq_value + mark.sleeve_value <= mark.equity
        assert mark.settled_cash >= 0 and mark.pending_cash >= 0
    broken = cs.DailyMark(
        session=DAYS[0], settled_cash=D("-1"), pending_cash=D("0"), qqq_units=D("1"),
        qqq_value=D("100"), sleeve_value=D("0"),
    )
    with pytest.raises(cs.FundingInvariantError):
        cs.check_funding_invariant(broken)


def _settlement_inputs(entry_day: int) -> CoreSatelliteInputs:
    days = _calendar(6)
    flat = {day: D("100") for day in days}
    return CoreSatelliteInputs(
        calendar=days,
        qqq_levels=flat,
        cash_factors={day: D("1") for day in days[1:]},
        fills=(
            SleeveFill(days[1], "A", FillSide.BUY, D("99"), D("100")),
            SleeveFill(days[3], "A", FillSide.SELL, D("99"), D("100")),
            SleeveFill(days[entry_day], "C", FillSide.BUY, D("90"), D("100")),
        ),
        marks={day: {"A": D("100"), "C": D("100")} for day in days},
        initial_equity=D("10000"),
    )


def test_exit_cash_funds_an_entry_on_the_next_session() -> None:
    days = _calendar(6)
    result = cs.reconstruct_core_satellite(_settlement_inputs(entry_day=4))
    assert result.status == cs.AVAILABLE
    assert result.funding_shortfalls == ()
    # The day-3 exit (9,890.10 settling day 4) covers C's 9,009: no QQQ sale on day 3.
    assert not [e for e in result.events if e.kind is EventKind.QQQ_SELL]
    entry = next(e for e in result.events if e.position_id == "C")
    assert entry.quantity == D("90")
    exit_ = next(e for e in result.events if e.kind is EventKind.SLEEVE_SELL)
    assert exit_.settles_on == days[4]
    # The 881.10 surplus returns to QQQ at day 4's close.
    reinvest = next(
        e for e in result.events if e.kind is EventKind.QQQ_BUY and e.session == days[4]
    )
    assert _close(reinvest.notional + reinvest.cost, D("9890.1") - D("9009"))


def test_exit_cash_cannot_fund_an_entry_on_the_same_session() -> None:
    days = _calendar(6)
    result = cs.reconstruct_core_satellite(_settlement_inputs(entry_day=3))
    assert result.status == cs.AVAILABLE
    # Day 0 keeps 9,909.90 for A and buys QQQ with the 90.10 left: 90.10 / 1.001 at 100.
    core_units = D("90.1") / D("1.001") / 100
    # Day 2: C needs 9,009 on day 3 but the day-3 exit settles only on day 4, so the
    # whole (tiny) core is sold; its proceeds settle on day 3.
    sale = next(e for e in result.events if e.kind is EventKind.QQQ_SELL)
    assert sale.session == days[2] and sale.settles_on == days[3]
    assert _close(sale.quantity, core_units)
    settled = core_units * 100 * D("0.999")
    [shortfall] = result.funding_shortfalls
    assert shortfall.session == days[3] and shortfall.position_id == "C"
    assert _close(shortfall.unfunded_cash, D("9009") - settled)
    entry = next(
        e for e in result.events if e.kind is EventKind.SLEEVE_BUY and e.position_id == "C"
    )
    assert _close(entry.quantity, settled / D("100.1"))
    assert _close(shortfall.quantity, D("90") - entry.quantity)
    for mark in result.marks:
        cs.check_funding_invariant(mark)
        assert mark.qqq_value + mark.sleeve_value <= mark.equity


def test_reduced_entry_sells_in_proportion_to_the_shadow_position() -> None:
    days = _calendar(4)
    result = cs.reconstruct_core_satellite(CoreSatelliteInputs(
        calendar=days,
        qqq_levels={day: D("100") for day in days},
        cash_factors={day: D("1") for day in days[1:]},
        # Shadow buys 20 x 100 = 2,000 but the research portfolio only has 1,001.
        fills=(
            SleeveFill(days[1], "A", FillSide.BUY, D("20"), D("100")),
            SleeveFill(days[2], "A", FillSide.SELL, D("10"), D("100")),
        ),
        marks={day: {"A": D("100")} for day in days},
        initial_equity=D("1001"),
    ))
    [shortfall] = result.funding_shortfalls
    assert shortfall.unfunded_cash == D("2002") - D("1001")
    buy = next(e for e in result.events if e.kind is EventKind.SLEEVE_BUY)
    assert buy.quantity == D("10")
    sell = next(e for e in result.events if e.kind is EventKind.SLEEVE_SELL)
    assert sell.quantity == D("5")  # half the Shadow quantity -> half the research quantity


def test_identical_fills_give_identical_core_behaviour_for_two_sleeves() -> None:
    base = cs.reconstruct_core_satellite(_ten_day_inputs())
    other_marks = {
        day: {key: value * D("1.1") for key, value in marks.items()}
        for day, marks in _ten_day_inputs().marks.items()
    }
    variant = cs.reconstruct_core_satellite(_ten_day_inputs(marks=other_marks))

    def core(result: cs.CoreSatelliteResult) -> list[cs.FundingEvent]:
        return [e for e in result.events if e.kind in (EventKind.QQQ_BUY, EventKind.QQQ_SELL)]

    assert core(base) == core(variant)
    assert [m.qqq_units for m in base.marks] == [m.qqq_units for m in variant.marks]
    assert base.marks[-1].equity != variant.marks[-1].equity


@pytest.mark.parametrize(
    ("override", "missing"),
    [
        ({"qqq_levels": {**LEVELS, DAYS[4]: None}}, (DAYS[4], "QQQ_LEVEL")),
        ({"cash_factors": {k: v for k, v in FACTORS.items() if k != DAYS[3]}},
         (DAYS[3], "CASH_FACTOR")),
        ({"marks": {**_ten_day_inputs().marks, DAYS[7]: {}}}, (DAYS[7], "MARK:B")),
    ],
)
def test_missing_inputs_make_the_curve_unavailable(
    override: dict[str, object], missing: tuple[date, str],
) -> None:
    result = cs.reconstruct_core_satellite(_ten_day_inputs(**override))
    assert result.status == cs.UNAVAILABLE
    assert missing in result.missing
    assert result.curve() == {}


def test_invalid_fills_are_rejected() -> None:
    with pytest.raises(ValueError, match="exceeds"):
        cs.reconstruct_core_satellite(_ten_day_inputs(fills=(
            SleeveFill(DAYS[2], "A", FillSide.BUY, D("1"), D("50")),
            SleeveFill(DAYS[3], "A", FillSide.SELL, D("2"), D("50")),
        )))
    with pytest.raises(ValueError, match="off the calendar"):
        cs.reconstruct_core_satellite(_ten_day_inputs(fills=(
            SleeveFill(date(2030, 1, 1), "A", FillSide.BUY, D("1"), D("50")),
        )))


def test_funding_price_sizes_the_previous_close_sale() -> None:
    fills = (
        SleeveFill(DAYS[2], "A", FillSide.BUY, D("100"), D("50"), funding_price=D("51")),
        SleeveFill(DAYS[5], "A", FillSide.SELL, D("100"), D("54")),
    )
    result = cs.reconstruct_core_satellite(_ten_day_inputs(fills=fills))
    sale = next(e for e in result.events if e.kind is EventKind.QQQ_SELL)
    assert _close(sale.notional, D("100") * 51 * D("1.001") / D("0.999"))


def test_same_flow_qqq_comparator() -> None:
    result = cs.qqq_comparator_curve(DAYS, LEVELS, D("100000"))
    assert result.status == cs.AVAILABLE
    units = D("100000") / D("1.001") / 100
    assert all(_close(result.curve[day] or D(0), units * LEVELS[day]) for day in DAYS)
    missing = cs.qqq_comparator_curve(DAYS, {**LEVELS, DAYS[1]: None}, D("100000"))
    assert missing.status == cs.UNAVAILABLE and missing.missing == ((DAYS[1], "QQQ_LEVEL"),)


def test_d1a_synthetic_curve_diagnostic() -> None:
    days = _calendar(3)
    levels = {days[0]: D("100"), days[1]: D("110"), days[2]: D("99")}
    notional = {days[0]: D("0"), days[1]: D("5000"), days[2]: D("0")}
    pnl = {days[1]: D("100"), days[2]: D("-50")}
    result = cs.d1a_synthetic_curve(days, levels, pnl, notional, D("10000"))
    # Day 1: 10,000 + 10,000 x 10 % + 100 - 0.0002 x 5,000 = 11,099.
    # Day 2: 11,099 + (11,099 - 5,000) x -10 % - 50 - 0.0002 x 5,000 = 10,438.10.
    assert result.curve == {days[0]: D("10000"), days[1]: D("11099"), days[2]: D("10438.1")}
    assert cs.d1a_synthetic_curve(days, levels, {}, notional, D("1")).status == cs.UNAVAILABLE


def test_exposure_matched_curve_diagnostic() -> None:
    days = _calendar(3)
    levels = {days[0]: D("100"), days[1]: D("110"), days[2]: D("99")}
    factors = {days[1]: D("1.001"), days[2]: D("1.001")}
    exposure = {days[0]: D("0.5"), days[1]: D("0"), days[2]: D("1")}
    result = cs.exposure_matched_curve(days, levels, factors, exposure, D("1000"))
    # Day 1: 1,000 x (1 + 0.5 x 10 % + 0.5 x 0.1 %) = 1,050.5; day 2 all cash: x 1.001.
    assert result.curve == {
        days[0]: D("1000"), days[1]: D("1050.5"), days[2]: D("1050.5") * D("1.001"),
    }
    bad = cs.exposure_matched_curve(days, levels, factors, {**exposure, days[1]: D("2")}, D("1"))
    assert bad.status == cs.UNAVAILABLE and bad.missing == ((days[1], "EXPOSURE"),)
