"""Total-return levels and the P-01 cash proxy (W-01a/W-01b; ledger M-01, P-01, N-03).

Pure functions, standard library only, shared by the scorecard, the research
replay, the docs/22 core-accumulation backtest and the dividend validation
command.

* Bars are split-adjusted and dividend-unadjusted (``history_backfill``
  ``_ADJUSTMENT_BASIS``), so a total-return level is rebuilt from the closes and
  the cash distributions: each distribution is reinvested at its ex-date close
  (docs/22 section 3): ``level_i = level_{i-1} x (close_i + D_i) / close_{i-1}``.
* Distribution amounts must be on the same split basis as the closes. A source
  that reports the declared (historical) per-share amount is converted by
  dividing by the ratio of every split executed after the ex-date
  (``split_adjusted_amount``); a split on or before the ex-date leaves it alone.
* Cash proxy (P-01, docs/22 section 3): FRED DTB3; idle cash held from session
  i-1 to session i grows by ``1 + DTB3/100 x calendar_days/365`` using the latest
  rate dated no later than session i-1 (forward-filled over holidays).
* Cross-check: a total-return level is compared with Yahoo's ``adjclose`` only as
  a check, never as data; the maximum relative discrepancy is reported and a
  breach of the threshold is a failure (``CrossCheck.passed``).
"""

from __future__ import annotations

import csv
import io
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path

# Completion test of W-01a: our total-return level vs Yahoo adjclose, every date.
MAX_TR_VS_ADJCLOSE = 0.001
# docs/22 section 3: Yahoo's own closes + dividends vs its adjclose (source sanity).
MAX_YAHOO_INTERNAL_DISCREPANCY = 0.01
# A single distribution larger than this share of its ex-date close is treated as
# a data error (typically an amount on the wrong split basis), never as income.
MAX_DISTRIBUTION_FRACTION = 0.25
DAYS_PER_YEAR_CASH = 365.0


class TotalReturnError(ValueError):
    """Inputs cannot produce an honest total-return level (stop, never fall back)."""


# ---------------------------------------------------------------------------
# Splits


@dataclass(frozen=True, slots=True)
class Split:
    """``split_to`` new shares for every ``split_from`` old shares (10:1 = 10/1)."""

    execution_date: date
    split_from: Decimal
    split_to: Decimal

    def __post_init__(self) -> None:
        if self.split_from <= 0 or self.split_to <= 0:
            raise TotalReturnError(f"invalid split ratio on {self.execution_date}")

    @property
    def ratio(self) -> Decimal:
        return self.split_to / self.split_from


def split_factor_after(ex_date: date, splits: Sequence[Split]) -> Decimal:
    """Product of the ratios of every split executed strictly after ``ex_date``."""
    factor = Decimal(1)
    for split in splits:
        if split.execution_date > ex_date:
            factor *= split.ratio
    return factor


def split_adjusted_amount(amount: Decimal, ex_date: date, splits: Sequence[Split]) -> Decimal:
    """Declared per-share amount restated on the split-adjusted (current-share) basis."""
    return amount / split_factor_after(ex_date, splits)


# ---------------------------------------------------------------------------
# Total-return levels


def total_return_index(dates: Sequence[date], close: Sequence[float],
                       dividends: Mapping[date, float]) -> list[float]:
    """Growth of 1 with each cash dividend reinvested at the ex-date close."""
    tr = [1.0]
    for i in range(1, len(close)):
        div = dividends.get(dates[i], 0.0)
        tr.append(tr[-1] * (close[i] + div) / close[i - 1])
    return tr


def total_return_closes(
    sessions: Sequence[date], closes: Sequence[float | None],
    dividends: Mapping[date, float],
) -> list[float | None]:
    """Total-return level in price units, aligned on ``sessions``.

    The level equals the close at the first observed session and then compounds
    ``(close_i + D) / close_prev`` where ``close_prev`` is the last observed close
    and ``D`` sums every distribution with an ex-date after the previous observed
    session and on or before session i (an ex-date that falls in a bar gap is
    reinvested at the next observed close). A session without a close stays None
    (the caller records the gap). Distributions on or before the first observed
    session belong to the base and are ignored. With no distributions the result
    is the close series itself.
    """
    if len(sessions) != len(closes):
        raise TotalReturnError("sessions and closes are not aligned")
    ordered = sorted(dividends.items())
    result: list[float | None] = []
    level: float | None = None
    previous_close: float | None = None
    previous_session: date | None = None
    pointer = 0
    for session, close in zip(sessions, closes, strict=True):
        if close is None or close <= 0:
            result.append(None)
            continue
        if level is None or previous_close is None or previous_session is None:
            level = float(close)
            while pointer < len(ordered) and ordered[pointer][0] <= session:
                pointer += 1
        else:
            paid = 0.0
            while pointer < len(ordered) and ordered[pointer][0] <= session:
                ex_date, amount = ordered[pointer]
                if ex_date > previous_session:
                    paid += amount
                pointer += 1
            if paid and paid > MAX_DISTRIBUTION_FRACTION * close:
                raise TotalReturnError(
                    f"distribution {paid} on {session} exceeds "
                    f"{MAX_DISTRIBUTION_FRACTION:.0%} of the close {close}: wrong split basis?")
            level *= (float(close) + paid) / previous_close
        result.append(level)
        previous_close = float(close)
        previous_session = session
    return result


# ---------------------------------------------------------------------------
# Cash proxy (P-01)


def parse_dtb3_csv(text: str) -> dict[date, float]:
    """FRED ``fredgraph.csv?id=DTB3``: ``observation_date,DTB3``; '.' or blank = missing."""
    rates: dict[date, float] = {}
    for row in csv.DictReader(io.StringIO(text)):
        value = row["DTB3"].strip()
        if value and value != ".":
            rates[date.fromisoformat(row["observation_date"])] = float(value)
    return rates


def load_dtb3(path: Path) -> dict[date, float]:
    return parse_dtb3_csv(path.read_text())


def cash_growth_factors(dates: Sequence[date], rates: dict[date, float]) -> list[float]:
    """Factor applied to idle cash from session i-1 to session i (docs/22 section 3)."""
    known = sorted(rates)
    factors = [1.0]
    ptr = 0
    last = rates[known[0]]
    for i in range(1, len(dates)):
        while ptr < len(known) and known[ptr] <= dates[i - 1]:
            last = rates[known[ptr]]
            ptr += 1
        days = (dates[i] - dates[i - 1]).days
        factors.append(1.0 + last / 100.0 * days / DAYS_PER_YEAR_CASH)
    return factors


def checked_cash_growth_factors(dates: Sequence[date], rates: Mapping[date, float]) -> list[float]:
    """``cash_growth_factors`` that stops when the rates do not cover the sessions.

    The first rate must be dated no later than the first session (no back-fill),
    and no rate may be missing for more than 10 calendar days before a session.
    """
    if len(dates) < 1:
        raise TotalReturnError("no sessions")
    if not rates or min(rates) > dates[0]:
        raise TotalReturnError(f"DTB3 does not cover the first session {dates[0]}")
    known = sorted(rates)
    ptr = 0
    for i in range(1, len(dates)):
        while ptr + 1 < len(known) and known[ptr + 1] <= dates[i - 1]:
            ptr += 1
        if (dates[i - 1] - known[ptr]).days > 10:
            raise TotalReturnError(f"DTB3 stale before {dates[i]} (last rate {known[ptr]})")
    return cash_growth_factors(dates, dict(rates))


def compounded(factors: Sequence[float], start: int = 1, end: int | None = None) -> float:
    """Growth of 1 over factors[start:end + 1] (factor i moves cash from i-1 to i)."""
    value = 1.0
    for factor in factors[start:(len(factors) if end is None else end + 1)]:
        value *= factor
    return value


# ---------------------------------------------------------------------------
# Cross-check against an independent adjusted close


@dataclass(frozen=True, slots=True)
class CrossCheck:
    symbol: str
    label: str
    sessions: int
    first: date | None
    last: date | None
    max_relative_discrepancy: float | None
    worst_date: date | None
    threshold: float
    missing_reference_dates: tuple[date, ...] = ()

    @property
    def passed(self) -> bool:
        return (
            self.sessions >= 2
            and not self.missing_reference_dates
            and self.max_relative_discrepancy is not None
            and self.max_relative_discrepancy <= self.threshold
        )

    def as_data(self) -> dict[str, object]:
        return {
            "symbol": self.symbol, "label": self.label, "sessions": self.sessions,
            "first": None if self.first is None else self.first.isoformat(),
            "last": None if self.last is None else self.last.isoformat(),
            "max_relative_discrepancy": self.max_relative_discrepancy,
            "worst_date": None if self.worst_date is None else self.worst_date.isoformat(),
            "threshold": self.threshold, "passed": self.passed,
            "missing_reference_dates": [d.isoformat() for d in self.missing_reference_dates[:10]],
            "missing_reference_count": len(self.missing_reference_dates),
        }


def adjclose_cross_check(
    symbol: str, label: str, sessions: Sequence[date], levels: Sequence[float],
    reference: Mapping[date, float], threshold: float,
) -> CrossCheck:
    """Max relative discrepancy between two growth paths, both normalized to 1 at the
    first session. Every session must exist in ``reference`` (else a failure)."""
    missing = tuple(day for day in sessions if day not in reference)
    if missing or len(sessions) < 2:
        return CrossCheck(symbol, label, len(sessions), sessions[0] if sessions else None,
                          sessions[-1] if sessions else None, None, None, threshold, missing)
    base_level, base_ref = levels[0], reference[sessions[0]]
    worst, worst_date = 0.0, sessions[0]
    for day, level in zip(sessions, levels, strict=True):
        discrepancy = abs((level / base_level) / (reference[day] / base_ref) - 1)
        if discrepancy > worst:
            worst, worst_date = discrepancy, day
    return CrossCheck(symbol, label, len(sessions), sessions[0], sessions[-1], worst,
                      worst_date, threshold)
