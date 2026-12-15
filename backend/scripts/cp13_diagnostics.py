"""CP1-3 a/b diagnostics: read (a) priority ranking, read (b) regime. One registered read each.

Specification: docs/reviews/2026-12-14-cp1-3-read-plan.md (AGREED), sections 2 (P1-P11), 3, 4,
6 and 8 (C1-C5); the CP1-3 Statement is docs/reviews/2026-12-12-checkpoint1-review.md section 12.
Input: the export described in ``scripts.cp13_schema`` (manifest verified first; any missing
column, unparseable value, hash or row-count mismatch stops the run before any table exists).
Output: ``cp13_<read>_result.json`` and ``cp13_<read>_result.md``, aggregates only (no candidate
row, symbol, price or individual candidate return). An existing result is never overwritten.

    python -m scripts.cp13_diagnostics b --export /export --out /out   # opens b_*.jsonl only
    python -m scripts.cp13_diagnostics a --export /export --out /out   # opens e*.jsonl only

Production code is imported, never edited or reimplemented: ``priority_sort_key`` and
``priority_values`` (ranking), ``regime_observations``, ``effective_regime`` and ``raw_regime``
(indicators), ``research_population_complete`` and the Massive normalizer. The one permitted
replay is R1 (the two-session confirmation loop over 11 stored raw regimes), tested for parity
against ``effective_regime``. One serializer is mirrored rather than imported, because its module
needs the database stack: the sensor payload writer's ``_json_safe``/``_hash_json``
(``persistence/champion.py``), tested for parity against production. The registered strategy
id is the imported ``identity.STRATEGY_ID``. No test, p-value, interval or standard error is
computed anywhere, and there is no table by stop distance (P7).
"""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from statistics import median
from typing import Any

from scripts import cp13_schema as sc
from scripts.cp13_schema import (
    BAR_ADJUSTMENT_BASIS,
    DAILY_BAR_CONFLICT,
    EVALUATION_INPUT_CONFLICT,
    HORIZONS,
    MASSIVE_ENDPOINT,
    MASSIVE_PROVIDER,
    OUTCOME_BASIS,
    OUTCOME_CUTOFF,
    PLANNER_SESSIONS,
    PRE_WINDOW_SESSIONS,
    PRIORITY_SESSIONS,
    REGIME_INPUT_SESSIONS,
    REGIME_OBSERVATIONS,
    RUNNING_HIGH_ANCHOR,
    SECTOR_STORED_FROM,
    SENSORS,
    STATISTICS_FLOOR,
    WIDE_PERIOD_FROM,
    WINDOW_END,
    WINDOW_START,
    ExportError,
    Row,
)
from swing_trading_assistant.ingestion.daily_bars import (
    BarIngestionError,
    MarketSession,
    NormalizedDailyBar,
    massive_bar_stamp,
    normalize_massive_daily_bars,
)
from swing_trading_assistant.paper_universe_coverage import research_population_complete
from swing_trading_assistant.providers.massive import MassiveDailyBarsResponse
from swing_trading_assistant.strategy.champion_v1.identity import STRATEGY_ID
from swing_trading_assistant.strategy.champion_v1.indicators import (
    effective_regime,
    raw_regime,
    regime_observations,
)
from swing_trading_assistant.strategy.champion_v1.models import DailyBar, SignalCandidate
from swing_trading_assistant.strategy.champion_v1.ranking import (
    priority_sort_key,
    priority_values,
)

# ===================================================================================== labels

UNKNOWN = "UNKNOWN"
PRESENT = "PRESENT"
IMMATURE = "IMMATURE"
UNAVAILABLE = "UNAVAILABLE"
NOT_APPLICABLE = "NOT APPLICABLE"
DATA_FAULT = "DATA FAULT"
OUTCOME_STATES = (PRESENT, UNAVAILABLE, IMMATURE, NOT_APPLICABLE, DATA_FAULT)
MATCH, MISMATCH, INPUT_UNKNOWN = "MATCH", "MISMATCH", "INPUT UNKNOWN"
NO_STORED_VALUE = "NO STORED VALUE"
RECOMPUTE_STATES = (MATCH, MISMATCH, INPUT_UNKNOWN, NO_STORED_VALUE)
COMPONENTS = (
    "excess_return_vs_qqq_20",
    "confirmation_count",
    "stop_distance_fraction",
    "median_dollar_volume_20",
)
PRIORITY_FIELDS = (*COMPONENTS, "symbol")
NEGATIVE, NONNEGATIVE = "negative", "nonnegative"
SIGNS = (NEGATIVE, NONNEGATIVE, UNKNOWN)
LEGACY, WIDE = "legacy", "wide"
PERIODS = (LEGACY, WIDE)
COMPLETE, INCOMPLETE, COMPLETENESS_UNKNOWN = "complete", "incomplete", "unknown"
COMPLETENESS = (COMPLETE, INCOMPLETE, COMPLETENESS_UNKNOWN)
GROUP_LABELS = ("third 0", "third 1", "third 2", "n below 3")
NOT_STORED = "NOT STORED"
NO_REASON_CODE = "no reason code"
REASON_CODES_NOT_STORED = "reason codes not stored"
# Fact 7: shadow outcomes are written for these evaluation statuses only.
OUTCOME_ELIGIBLE_STATUSES = frozenset({"ACCEPTED", "CAPACITY_SKIPPED", "REJECTED"})
REGIMES = ("GREEN", "YELLOW", "RED")

# C3 reasons, in check order (the first failing one is reported).
NO_EVALUATION = "no evaluation"
R_IDENTITY = "1 strategy identity not unique"
R_NO_EXPECTED = "2 no dated expected member set"
R_ROSTER = "2 roster not reconciled with expected member set"
R_CALENDAR = "3 calendar does not establish the 252 used sessions"
R_CONFLICT = "3 blocking conflict event"
R_KEY = "4 priority key incomplete or invalid"
R_SYMBOL = "4 normalized symbols not unique"
R_RANK = "5 stored selection ranks inconsistent with the rebuilt order"
UNRESOLVED_CALENDAR = "unresolved calendar"


def _norm(symbol: str) -> str:
    return symbol.strip().upper()


# =================================================================================== calendar


class Calendar:
    def __init__(self, rows: Sequence[Row]) -> None:
        self.sessions = tuple(
            MarketSession(row["session_date"], row["open_at"], row["close_at"]) for row in rows
        )
        self.dates = tuple(item.session_date for item in self.sessions)
        self.index = {value: position for position, value in enumerate(self.dates)}

    def ending(self, session: date, count: int) -> tuple[MarketSession, ...] | None:
        position = self.index.get(session)
        if position is None or position + 1 < count:
            return None
        return self.sessions[position + 1 - count : position + 1]

    def after(self, session: date, steps: int) -> date | None:
        position = self.index.get(session)
        if position is None or position + steps >= len(self.dates):
            return None
        return self.dates[position + steps]

    def window(self) -> tuple[date, ...]:
        return tuple(d for d in self.dates if WINDOW_START <= d <= WINDOW_END)


def _validate_calendar(calendar: Calendar, *, last: date, name: str) -> None:
    for row in calendar.sessions:
        if row.close_at <= row.open_at:
            raise ExportError(f"{name}: close_at must follow open_at ({row.session_date})")
    if WINDOW_START not in calendar.index or WINDOW_END not in calendar.index:
        raise ExportError(f"{name}: the window's first and last sessions must be present")
    if calendar.index[WINDOW_START] < PRE_WINDOW_SESSIONS:
        raise ExportError(f"{name}: fewer than {PRE_WINDOW_SESSIONS} sessions before the window")
    if calendar.dates[-1] > last:
        raise ExportError(f"{name}: out-of-scope session after {last.isoformat()}")
    if last not in calendar.index:
        raise ExportError(f"{name}: the calendar must include {last.isoformat()}")
    if RUNNING_HIGH_ANCHOR not in calendar.index:
        raise ExportError(f"{name}: the running-high anchor session is missing")


def _validate_outcome_cutoff(calendar: Calendar, *, name: str) -> None:
    """P1/P6: the tenth session after WINDOW_END must be exactly OUTCOME_CUTOFF.

    Checked before either maturity table exists; a missing interior session (with the cutoff
    still present) stops the run instead of turning a mature horizon into IMMATURE.
    """
    tenth = calendar.after(WINDOW_END, max(HORIZONS))
    if tenth != OUTCOME_CUTOFF:
        raise ExportError(
            f"{name}: the tenth session after {WINDOW_END.isoformat()} must be"
            f" {OUTCOME_CUTOFF.isoformat()} (calendar gives"
            f" {'none' if tenth is None else tenth.isoformat()})"
        )


# ======================================================= F2: the payload writer's hash


def _writer_json_safe(value: Any) -> Any:
    """Mirror of ``persistence.champion._json_safe`` (parity-tested against production)."""
    if isinstance(value, dict):
        return {str(key): _writer_json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_writer_json_safe(item) for item in value]
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat()
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return value


def writer_content_hash(value: Any) -> str:
    """Mirror of ``persistence.champion._hash_json``: the stored payload ``content_hash``.

    Applied to the envelope as the loader parsed it (Python ``json`` defaults, as psycopg reads
    ``jsonb``). A value that does not reproduce its hash is an integrity failure, never repaired.
    """
    text = json.dumps(_writer_json_safe(value), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()


# ============================================================== C2: sensor inputs of a cut


@dataclass(frozen=True, slots=True)
class Attribution:
    """C2 for one sensor and one signal session; histories are distinct admissible inputs."""

    symbol: str
    session: date
    matching: int
    eligible: int
    integrity_failures: int  # eligible payloads whose envelope does not hash to content_hash
    normalized: int
    histories: tuple[tuple[NormalizedDailyBar, ...], ...]
    unknown_reason: str | None

    @property
    def known(self) -> bool:
        return bool(self.histories)


def _planner_request(row: Row, symbol: str, start: date, end: date) -> bool:
    payload = row["payload"]
    request = payload.get("request")
    return (
        row["provider"] == MASSIVE_PROVIDER
        and row["endpoint"] == MASSIVE_ENDPOINT
        and row["symbol"] == symbol
        and isinstance(request, dict)
        # Exactly the planner's envelope: any purpose (history-backfill or other) excludes it.
        and set(request) == {"symbol", "start", "end", "adjusted"}
        and request["symbol"] == symbol
        and request["adjusted"] is True
        and request["start"] == start.isoformat()
        and request["end"] == end.isoformat()
    )


def _normalize_payload(
    row: Row, symbol: str, sessions: tuple[MarketSession, ...]
) -> tuple[NormalizedDailyBar, ...]:
    response = row["payload"].get("response")
    if not isinstance(response, dict):
        raise BarIngestionError("response is not an object")
    results = response.get("results")
    if not isinstance(results, list) or not all(isinstance(item, dict) for item in results):
        raise BarIngestionError("results must be an array of objects")
    return normalize_massive_daily_bars(
        MassiveDailyBarsResponse(
            symbol=symbol,
            status=str(response.get("status")),
            results=tuple(results),
            raw_payload=response,
        ),
        expected_sessions=sessions,
        ingested_at=row["retrieved_at"],
    )


def _values_key(history: Sequence[NormalizedDailyBar]) -> tuple[tuple[Any, ...], ...]:
    return tuple(
        (b.bar.session, b.bar.open, b.bar.high, b.bar.low, b.bar.close, b.bar.volume)
        for b in history
    )


def attribute_sensor(
    *,
    symbol: str,
    session: date,
    calendar: Calendar,
    payloads: Sequence[Row],
    newest_evaluation: datetime | None,
    sensor_hashes: Iterable[tuple[str, ...]],
) -> Attribution:
    sessions = calendar.ending(session, PLANNER_SESSIONS)
    if sessions is None:
        return Attribution(symbol, session, 0, 0, 0, 0, (), "calendar")
    start = sessions[0].session_date
    matching = sorted(
        (row for row in payloads if _planner_request(row, symbol, start, session)),
        key=lambda row: (row["retrieved_at"], row["payload_id"]),
    )
    eligible = [
        row
        for row in matching
        if newest_evaluation is not None and row["retrieved_at"] <= newest_evaluation
    ]
    # F2: verify the stored envelope against its content hash before admitting it.
    verified = [
        row for row in eligible if writer_content_hash(row["payload"]) == row["content_hash"]
    ]
    normalized: list[tuple[NormalizedDailyBar, ...]] = []
    for row in verified:
        try:
            normalized.append(_normalize_payload(row, symbol, sessions))
        except (BarIngestionError, KeyError, TypeError, ValueError, OverflowError):
            continue
    distinct_hashes = set(sensor_hashes)
    reason: str | None = None
    admissible: list[tuple[NormalizedDailyBar, ...]]
    if newest_evaluation is None:
        admissible, reason = [], "no evaluation for the session"
    elif len(distinct_hashes) > 1:
        admissible, reason = [], "sensor evaluations disagree on ordered hashes"
    elif distinct_hashes:
        (expected,) = distinct_hashes
        admissible = [
            item for item in normalized if tuple(b.raw_content_hash for b in item) == expected
        ]
    else:
        admissible = normalized
    unique: dict[tuple[tuple[Any, ...], ...], tuple[NormalizedDailyBar, ...]] = {}
    for item in admissible:
        unique.setdefault(_values_key(item), item)
    if not unique and reason is None:
        reason = "no admissible payload"
    return Attribution(
        symbol,
        session,
        len(matching),
        len(eligible),
        len(eligible) - len(verified),
        len(normalized),
        tuple(unique.values()),
        reason,
    )


def _sign(value: Decimal) -> str:
    return NEGATIVE if value < 0 else NONNEGATIVE


def qqq_return_sign(attribution: Attribution) -> str:
    """P5: sign of close[t] / close[t-20] - 1 over the distinct endpoint pairs that occur
    together within one admissible history (never a cross pairing of different histories)."""
    if not attribution.known:
        return UNKNOWN
    pairs = {(h[-PRIORITY_SESSIONS].bar.close, h[-1].bar.close) for h in attribution.histories}
    signs = {_sign(end / begin - Decimal(1)) for begin, end in pairs}
    return signs.pop() if len(signs) == 1 else UNKNOWN


def qqq_priority_bars(attribution: Attribution) -> list[DailyBar] | None:
    """C1/C2: the QQQ 21-session input when its two endpoint closes are uniquely attributed."""
    if not attribution.known:
        return None
    pairs = {(h[-PRIORITY_SESSIONS].bar.close, h[-1].bar.close) for h in attribution.histories}
    if len(pairs) != 1:
        return None
    return [b.bar for b in attribution.histories[0][-PRIORITY_SESSIONS:]]


@dataclass(frozen=True, slots=True)
class Drawdown:
    point: Decimal | None
    lower: Decimal | None
    upper: Decimal | None
    unknown_reason: str | None


def qqq_drawdown(attribution: Attribution, session: date) -> Drawdown:
    """P9: running high of comparable closes from the anchor through t, with C2's bounds."""
    if not attribution.known:
        return Drawdown(None, None, None, attribution.unknown_reason or "no admissible input")
    per_session: dict[date, list[Decimal]] = defaultdict(list)
    for history in attribution.histories:
        dates = [b.bar.session for b in history]
        if RUNNING_HIGH_ANCHOR not in dates or dates[-1] != session:
            return Drawdown(None, None, None, "anchor history missing")
        for item in history:
            if RUNNING_HIGH_ANCHOR <= item.bar.session <= session:
                per_session[item.bar.session].append(item.bar.close)
    lows = {s: min(v) for s, v in per_session.items()}
    highs = {s: max(v) for s, v in per_session.items()}
    prior = [s for s in per_session if s < session]
    if not prior:
        return Drawdown(None, None, None, "anchor history missing")
    max_prior_high = max(highs[s] for s in prior)
    max_prior_low = max(lows[s] for s in prior)
    lower = lows[session] / max(lows[session], max_prior_high) - Decimal(1)
    upper = highs[session] / max(highs[session], max_prior_low) - Decimal(1)
    return Drawdown(lower if lower == upper else None, lower, upper, None)


# ============================================================================ R1 and R2


def r1_effective(raw_regimes: Sequence[str]) -> str | None:
    """R1: the two-session confirmation rule replayed from empty state (parity-tested)."""
    effective: str | None = None
    pending: str | None = None
    pending_count = 0
    for current in raw_regimes:
        if current == effective:
            pending, pending_count = None, 0
            continue
        if current == pending:
            pending_count += 1
        else:
            pending, pending_count = current, 1
        if pending_count >= 2:
            effective, pending, pending_count = current, None, 0
    return effective


@dataclass(frozen=True, slots=True)
class R2Result:
    history: tuple[dict[str, Any], ...] | None
    effective: str | None
    unknown_reason: str | None


def r2_regime(attributions: Mapping[str, Attribution]) -> R2Result:
    """R2: production functions on the unambiguous original 210-session sensor inputs."""
    inputs: dict[str, list[DailyBar]] = {}
    for symbol in SENSORS:
        attribution = attributions[symbol]
        if not attribution.known:
            return R2Result(None, None, f"{symbol}: {attribution.unknown_reason}")
        closes = {
            tuple(b.bar.close for b in h[-REGIME_INPUT_SESSIONS:]) for h in attribution.histories
        }
        if len(closes) != 1:
            return R2Result(None, None, f"{symbol}: ambiguous original input")
        inputs[symbol] = [b.bar for b in attribution.histories[0][-REGIME_INPUT_SESSIONS:]]
    observations = regime_observations(inputs["SPY"], inputs["QQQ"], inputs["XLK"])
    regime = effective_regime(inputs["SPY"], inputs["QQQ"], inputs["XLK"])
    history = tuple(
        {
            "session": o.session.isoformat(),
            "predicates": list(o.predicates),
            "score": o.score,
            "raw_regime": o.raw_regime.value,
        }
        for o in observations
    )
    return R2Result(history, None if regime is None else regime.value, None)


@dataclass(frozen=True, slots=True)
class StoredRegime:
    status: str  # VALID, NO EVALUATION, DISAGREEMENT, INVALID
    distinct_records: int
    history: tuple[dict[str, Any], ...] | None = None
    effective: str | None = None


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def stored_regime(session: date, evaluations: Sequence[Row], calendar: Calendar) -> StoredRegime:
    """P8: consensus across the session's complete stored histories and effective regimes."""
    if not evaluations:
        return StoredRegime("NO EVALUATION", 0)
    records = {
        (_canonical(row["regime_history"]), row["effective_regime"]) for row in evaluations
    }
    if len(records) > 1:
        return StoredRegime("DISAGREEMENT", len(records))
    history = evaluations[0]["regime_history"]
    effective = evaluations[0]["effective_regime"]
    sessions = calendar.ending(session, REGIME_OBSERVATIONS)
    if (
        sessions is None
        or not isinstance(history, list)
        or len(history) != REGIME_OBSERVATIONS
        or effective not in REGIMES
    ):
        return StoredRegime("INVALID", 1)
    for item, expected in zip(history, sessions, strict=True):
        if (
            not isinstance(item, dict)
            or set(item) != {"session", "predicates", "score", "raw_regime"}
            or item["session"] != expected.session_date.isoformat()
            or not isinstance(item["predicates"], list)
            or len(item["predicates"]) != 5
            or any(not isinstance(p, bool) for p in item["predicates"])
            or isinstance(item["score"], bool)
            or not isinstance(item["score"], int)
            or item["score"] != sum(item["predicates"])
            or item["raw_regime"] != raw_regime(item["score"]).value
        ):
            return StoredRegime("INVALID", 1)
    return StoredRegime("VALID", 1, tuple(history), effective)


# ============================================================= C1: candidate priority inputs


def parse_priority(priority: Any, symbol: str) -> tuple[Decimal, int, Decimal, Decimal, str] | None:
    """The stored key in native types, or None when incomplete or invalid (C3 check 4)."""
    if not isinstance(priority, dict) or set(priority) != set(PRIORITY_FIELDS):
        return None
    try:
        excess = sc.parse_decimal(priority["excess_return_vs_qqq_20"])
        stop = sc.parse_decimal(priority["stop_distance_fraction"])
        volume = sc.parse_decimal(priority["median_dollar_volume_20"])
    except ValueError:
        return None
    confirmations = priority["confirmation_count"]
    key_symbol = priority["symbol"]
    if (
        isinstance(confirmations, bool)
        or not isinstance(confirmations, int)
        or not isinstance(key_symbol, str)
        or key_symbol != _norm(symbol)
    ):
        return None
    return (excess, confirmations, stop, volume, key_symbol)


def stored_components(priority: Any) -> dict[str, Any]:
    """B: each stored comparison component on its own; None when absent or invalid.

    Independent of key completeness: an incomplete or invalid key still makes the session
    ORDER NOT VERIFIED (``parse_priority``), but a valid component stays comparable.
    """
    values: dict[str, Any] = dict.fromkeys(COMPONENTS)
    if not isinstance(priority, dict):
        return values
    for component in ("excess_return_vs_qqq_20", "stop_distance_fraction",
                      "median_dollar_volume_20"):
        if component in priority:
            try:
                values[component] = sc.parse_decimal(priority[component])
            except ValueError:
                values[component] = None
    confirmations = priority.get("confirmation_count")
    if isinstance(confirmations, int) and not isinstance(confirmations, bool):
        values["confirmation_count"] = confirmations
    return values


def recover_candidate_bars(
    candidate: Row, versions: Sequence[Row], calendar: Calendar
) -> tuple[list[DailyBar | None] | None, list[str]]:
    """C1: the 21 original bars from retained raw bar objects, hashes verified, per session.

    Returns None when the 21-session calendar alignment or the 21 hashes are missing; otherwise
    one entry per aligned session, None where that session's original input is not established
    (E: availability is decided per component from these entries), and the distinct reasons.
    """
    sessions = calendar.ending(candidate["signal_session"], PRIORITY_SESSIONS)
    hashes = candidate["bar_content_hashes"]
    if sessions is None or len(hashes) < PRIORITY_SESSIONS:
        return None, ["fewer than 21 aligned hashes or sessions"]
    cut = candidate["created_at"]
    bars: list[DailyBar | None] = []
    reasons: list[str] = []

    def fail(reason: str) -> None:
        bars.append(None)
        if reason not in reasons:
            reasons.append(reason)

    for market_session, expected in zip(sessions, hashes[-PRIORITY_SESSIONS:], strict=True):
        matches = [
            row
            for row in versions
            if row["session_date"] == market_session.session_date
            and row["provider"] == MASSIVE_PROVIDER
            and row["adjustment_basis"] == BAR_ADJUSTMENT_BASIS
            and row["raw_content_hash"] == expected
            and row["version_at"] <= cut
        ]
        if len(matches) != 1:
            fail("no unique stored version for a hash")
            continue
        raw = matches[0]["raw_bar"]
        retrieved = matches[0]["payload_retrieved_at"]
        if raw is None or retrieved is None or retrieved > cut:
            fail("raw bar object not retained by the cut")
            continue
        if hashlib.sha256(_canonical(raw).encode()).hexdigest() != expected:
            fail("raw bar object hash not verified")
            continue
        try:
            (normalized,) = normalize_massive_daily_bars(
                MassiveDailyBarsResponse(
                    symbol=candidate["symbol"], status="OK", results=(raw,), raw_payload={}
                ),
                expected_sessions=(market_session,),
                ingested_at=cut,
            )
        except (BarIngestionError, KeyError, TypeError, ValueError, OverflowError):
            fail("production normalization failed")
            continue
        if normalized.raw_content_hash != expected:
            fail("normalized hashes differ")
            continue
        bars.append(normalized.bar)
    return bars, reasons


def recompute_priority(
    candidate: Row,
    stored: Mapping[str, Any],
    bars: Sequence[DailyBar | None] | None,
    qqq: list[DailyBar] | None,
    calendar: Calendar,
) -> dict[str, str]:
    """C1: MATCH / MISMATCH / INPUT UNKNOWN / NO STORED VALUE per component.

    Never replaces the stored key. The production ``priority_values`` computes every component;
    where an input is unknown a placeholder stands in, and a component that depends on a
    placeholder is INPUT UNKNOWN, never compared (E): the excess return needs the symbol's bars
    at t-20 and t and a uniquely attributed QQQ pair; the median dollar volume needs the final 20
    bars. A component whose own stored value is absent or invalid is NO STORED VALUE (B).
    """
    sessions = calendar.ending(candidate["signal_session"], PRIORITY_SESSIONS)
    aligned = sessions is not None and bars is not None and len(bars) == PRIORITY_SESSIONS
    maximum_entry = candidate["candidate_maximum_entry"]
    initial_stop = candidate["candidate_initial_stop"]
    prices_known = maximum_entry is not None and initial_stop is not None and maximum_entry != 0
    confirmations = candidate["candidate_confirmation_count"]
    values = None
    if sessions is not None:
        symbol_bars = [
            bar
            if aligned and bars is not None and (bar := bars[i]) is not None
            else DailyBar(s.session_date, Decimal(1), Decimal(1), Decimal(1), Decimal(1),
                          Decimal(1))
            for i, s in enumerate(sessions)
        ]
        signal = candidate["signal_session"]
        values = priority_values(
            symbol=_norm(candidate["symbol"]),
            bars=symbol_bars,
            qqq_bars=qqq if qqq is not None else symbol_bars,
            candidate=SignalCandidate(
                pivot_session=signal,
                signal_session=signal,
                pivot_high=Decimal(1),
                pullback_low=Decimal(1),
                pullback_depth=Decimal(0),
                atr14=Decimal(0),
                confirmation_count=confirmations if confirmations is not None else 0,
                confirmation_predicates=(False, False, False),
                entry_trigger=Decimal(1),
                maximum_entry=maximum_entry if prices_known else Decimal(1),
                initial_stop=initial_stop if prices_known else Decimal(0),
            ),
        )
    excess_known = (
        aligned and bars is not None and bars[0] is not None and bars[-1] is not None
        and qqq is not None
    )
    volume_known = aligned and bars is not None and all(b is not None for b in bars[1:])

    def compare(component: str, known: bool, position: int) -> str:
        if stored[component] is None:
            return NO_STORED_VALUE
        if not known or values is None:
            return INPUT_UNKNOWN
        return MATCH if values[position] == stored[component] else MISMATCH

    return {
        "excess_return_vs_qqq_20": compare("excess_return_vs_qqq_20", excess_known, 0),
        "confirmation_count": (
            NO_STORED_VALUE
            if stored["confirmation_count"] is None
            else INPUT_UNKNOWN
            if confirmations is None
            else MATCH
            if confirmations == stored["confirmation_count"]
            else MISMATCH
        ),
        "stop_distance_fraction": compare("stop_distance_fraction", prices_known, 2),
        "median_dollar_volume_20": compare("median_dollar_volume_20", volume_known, 3),
    }


# ============================================================================ C3: the order


@dataclass(slots=True)
class SessionOrder:
    session: date
    evaluations: int
    candidates: int
    verified: bool
    reason: str | None
    rank_check: str | None = None  # "consistent" or "uninformative" when verified
    later_conflicts: int = 0
    groups: dict[str, str] = field(default_factory=dict)  # evaluation_id -> group label


def priority_group(rank: int, count: int) -> int:
    """P4: floor(3 x (r - 1) / n) for one-based rank r."""
    return (3 * (rank - 1)) // count


def verify_session_order(
    *,
    session: date,
    evaluations: Sequence[Row],
    expected: set[str] | None,
    candidates: Sequence[Row],
    conflicts: Sequence[Row],
    calendar: Calendar,
) -> SessionOrder:
    """C3 with GPT's clarifications; reports the first failing reason."""
    result = SessionOrder(session, len(evaluations), len(candidates), False, None)
    if not evaluations:
        result.reason = NO_EVALUATION
        return result
    identities = {
        (r["strategy_id"], r["strategy_version"], r["parameter_hash"], r["code_hash"])
        for r in evaluations
    }
    if len(identities) != 1:
        result.reason = R_IDENTITY
        return result
    if not expected:
        result.reason = R_NO_EXPECTED
        return result
    counts = Counter(_norm(r["symbol"]) for r in evaluations)
    if set(counts) != expected or any(value != 1 for value in counts.values()):
        result.reason = R_ROSTER
        return result
    used = calendar.ending(session, PLANNER_SESSIONS)
    if used is None:
        result.reason = R_CALENDAR
        return result
    used_dates = {s.session_date for s in used}
    (strategy_id, strategy_version, _, _) = next(iter(identities))
    newest = max(r["created_at"] for r in evaluations)
    keys = {f"{strategy_id}:{strategy_version}:{symbol}:{session.isoformat()}" for symbol in counts}
    members = {(r["instrument_id"], _norm(r["symbol"])) for r in evaluations}
    later = 0
    for event in conflicts:
        if event["action"] == EVALUATION_INPUT_CONFLICT and event["evaluation_key"] in keys:
            if event["occurred_at"] <= newest:
                result.reason = R_CONFLICT
                return result
            later += 1
        elif (
            event["action"] == DAILY_BAR_CONFLICT
            and event["symbol"] is not None
            and (event["entity_id"], _norm(event["symbol"])) in members
            and event["session"] in used_dates
        ):
            result.reason = R_CONFLICT
            return result
    parsed = [(row, parse_priority(row["priority"], row["symbol"])) for row in candidates]
    if any(values is None for _, values in parsed):
        result.reason = R_KEY
        return result
    if len({_norm(row["symbol"]) for row in candidates}) != len(candidates):
        result.reason = R_SYMBOL
        return result
    ordered = sorted(parsed, key=lambda item: priority_sort_key(item[1]))  # type: ignore[arg-type]
    ranks = [row["selection_rank"] for row, _ in ordered if row["selection_rank"] is not None]
    if any(rank <= 0 for rank in ranks) or any(
        ranks[i] <= ranks[i - 1] for i in range(1, len(ranks))
    ):
        result.reason = R_RANK
        return result
    result.verified = True
    result.rank_check = "uninformative" if len(ranks) <= 1 else "consistent"
    result.later_conflicts = later
    count = len(ordered)
    for rank, (row, _) in enumerate(ordered, start=1):
        result.groups[row["evaluation_id"]] = (
            GROUP_LABELS[3] if count < 3 else GROUP_LABELS[priority_group(rank, count)]
        )
    return result


# ========================================================================= P6: outcome state


@dataclass(frozen=True, slots=True)
class OutcomeState:
    state: str
    close_return: Decimal | None = None
    fault: str | None = None


def outcome_state(
    candidate: Row, horizon: int, rows: Sequence[Row], calendar: Calendar
) -> OutcomeState:
    if candidate["status"] not in OUTCOME_ELIGIBLE_STATUSES:
        return OutcomeState(NOT_APPLICABLE)
    signal = candidate["signal_session"]
    expected = calendar.after(signal, horizon)
    if expected is None:
        # A: a horizon session the calendar cannot resolve is never IMMATURE.
        return OutcomeState(DATA_FAULT, fault=UNRESOLVED_CALENDAR)
    if expected > OUTCOME_CUTOFF:  # IMMATURE only when demonstrably after the cutoff
        if rows:
            return OutcomeState(DATA_FAULT, fault="outcome row for an immature horizon")
        return OutcomeState(IMMATURE)
    if not rows:
        return OutcomeState(UNAVAILABLE)
    if len(rows) > 1:
        return OutcomeState(DATA_FAULT, fault="duplicate outcome rows")
    (row,) = rows
    if row["basis"] != OUTCOME_BASIS:
        return OutcomeState(DATA_FAULT, fault="wrong basis")
    if row["signal_session"] != signal or row["observed_through_session"] != expected:
        return OutcomeState(DATA_FAULT, fault="wrong session")
    return OutcomeState(PRESENT, row["close_return"])


# ==================================================================== P7: cells and tables


@dataclass(frozen=True, slots=True)
class Observation:
    evaluation_id: str
    session: date
    horizon: int
    state: str
    close_return: Decimal | None
    status: str
    status_label: str
    group: str | None  # None when the session's order is not verified
    sector: str
    sign: str
    period: str
    completeness: str


def _mean(values: Sequence[Decimal]) -> Decimal:
    return sum(values, Decimal(0)) / Decimal(len(values))


def cell_statistics(observations: Sequence[Observation]) -> dict[str, Any]:
    """P7 cell: counts always; statistics only with at least 10 PRESENT observations."""
    counts = Counter(o.state for o in observations)
    present = [o for o in observations if o.state == PRESENT]
    by_session: dict[date, list[Decimal]] = defaultdict(list)
    for o in present:
        assert o.close_return is not None
        by_session[o.session].append(o.close_return)
    cell: dict[str, Any] = {
        "candidates": len(observations),
        **{state: counts.get(state, 0) for state in OUTCOME_STATES},
        "sessions_with_present": len(by_session),
    }
    if len(present) < STATISTICS_FLOOR:
        cell["statistics"] = "counts only (fewer than 10 PRESENT)"
        return cell
    values = [o.close_return for o in present if o.close_return is not None]
    cell["statistics"] = {
        "candidate_weighted_mean": _mean(values),
        "candidate_weighted_median": median(values),
        "share_above_zero": Decimal(sum(1 for v in values if v > 0)) / Decimal(len(values)),
        "session_weighted_mean": _mean([_mean(v) for _, v in sorted(by_session.items())]),
        "session_weighted_sessions": len(by_session),
    }
    return cell


def paired_statistics(
    observations: Sequence[Observation],
    first: Callable[[Observation], bool],
    second: Callable[[Observation], bool],
) -> dict[str, Any]:
    """P7 T5/T6: one difference per session with a PRESENT observation on each side.

    F5: per side, the observation count by outcome state (PRESENT, UNAVAILABLE and the rest);
    one-sided sessions split by the side that had no PRESENT observation. No estimate changes.
    """
    sides: dict[date, tuple[list[Decimal], list[Decimal]]] = defaultdict(lambda: ([], []))
    side_states: tuple[Counter[str], Counter[str]] = (Counter(), Counter())
    for o in observations:
        side = 0 if first(o) else 1 if second(o) else None
        if side is None:
            continue
        side_states[side][o.state] += 1
        if o.state != PRESENT or o.close_return is None:
            continue
        sides[o.session][side].append(o.close_return)
    differences: list[Decimal] = []
    second_missing = first_missing = 0
    for _, (a, b) in sorted(sides.items()):
        if a and b:
            differences.append(_mean(a) - _mean(b))
        elif a:
            second_missing += 1
        elif b:
            first_missing += 1
    cell: dict[str, Any] = {
        "paired_sessions": len(differences),
        "positive": sum(1 for d in differences if d > 0),
        "zero": sum(1 for d in differences if d == 0),
        "negative": sum(1 for d in differences if d < 0),
        "one_sided_sessions": second_missing + first_missing,
        "one_sided_sessions_second_side_missing": second_missing,
        "one_sided_sessions_first_side_missing": first_missing,
        **{
            f"{name}_side_observations": {
                "total": sum(counts.values()),
                **{state: counts.get(state, 0) for state in OUTCOME_STATES},
            }
            for name, counts in zip(("first", "second"), side_states, strict=True)
        },
    }
    if len(differences) < STATISTICS_FLOOR:
        cell["statistics"] = "counts only (fewer than 10 paired sessions)"
    else:
        cell["statistics"] = {"mean": _mean(differences), "median": median(differences)}
    return cell


def _order(values: Sequence[str]) -> Callable[[str], tuple[int, str]]:
    return lambda v: (values.index(v) if v in values else len(values), v)


_SIGN_ORDER = _order(SIGNS)
_PERIOD_ORDER = _order(PERIODS)
_COMPLETENESS_ORDER = _order(COMPLETENESS)
_GROUP_ORDER = _order(GROUP_LABELS)


def _population_key(o: Observation) -> tuple[int, str, str, str]:
    return (o.horizon, o.sign, o.period, o.completeness)


def _sort_population(key: tuple[int, str, str, str]) -> tuple[Any, ...]:
    h, s, p, c = key
    return (h, _SIGN_ORDER(s), _PERIOD_ORDER(p), _COMPLETENESS_ORDER(c))


def grouped_table(
    observations: Sequence[Observation],
    dimensions: Sequence[tuple[str, Callable[[Observation], str | None], Callable[[str], Any]]],
) -> list[dict[str, Any]]:
    cells: dict[tuple[Any, ...], list[Observation]] = defaultdict(list)
    for o in observations:
        values = tuple(fn(o) for _, fn, _ in dimensions)
        if any(v is None for v in values):
            continue
        cells[(*_population_key(o), *values)].append(o)

    def sort_key(key: tuple[Any, ...]) -> tuple[Any, ...]:
        return (
            *_sort_population(key[:4]),
            *(order(v) for (_, _, order), v in zip(dimensions, key[4:], strict=True)),
        )

    table = []
    for key in sorted(cells, key=sort_key):
        h, s, p, c = key[:4]
        cell = {"horizon": h, "qqq_sign": s, "period": p, "completeness": c}
        cell.update({name: v for (name, _, _), v in zip(dimensions, key[4:], strict=True)})
        cell.update(cell_statistics(cells[key]))
        table.append(cell)
    return table


def paired_table(
    observations: Sequence[Observation],
    first: Callable[[Observation], bool],
    second: Callable[[Observation], bool],
    labels: tuple[str, str] = ("first", "second"),
) -> list[dict[str, Any]]:
    cells: dict[tuple[int, str, str, str], list[Observation]] = defaultdict(list)
    for o in observations:
        if first(o) or second(o):
            cells[_population_key(o)].append(o)
    table = []
    for key in sorted(cells, key=_sort_population):
        h, s, p, c = key
        cell = {
            "horizon": h, "qqq_sign": s, "period": p, "completeness": c,
            "first_side": labels[0], "second_side": labels[1],
        }
        cell.update(paired_statistics(cells[key], first, second))
        table.append(cell)
    return table


def status_label(candidate: Row) -> str:
    """T2: ACCEPTED; CAPACITY_SKIPPED by first reason code; any other status as found."""
    status = candidate["status"]
    if status != "CAPACITY_SKIPPED":
        return str(status)
    codes = candidate["reason_codes"]
    if codes is None:
        return f"CAPACITY_SKIPPED: {REASON_CODES_NOT_STORED}"
    return f"CAPACITY_SKIPPED: {codes[0] if codes else NO_REASON_CODE}"


def sector_label(candidate: Row) -> str:
    """T4: as stored at the signal; NOT STORED before 2026-10-13; a stored unknown is kept."""
    if candidate["signal_session"] < SECTOR_STORED_FROM:
        return NOT_STORED
    sector = candidate["sector"]
    if sector is None:
        return NOT_STORED
    canonical = sector.get("canonical_sector")
    if isinstance(canonical, str) and canonical:
        return canonical
    return f"no canonical sector ({sector.get('status')})"


# ================================================================================= read (a)


def _group_rows(rows: Iterable[Row], key: str) -> dict[Any, list[Row]]:
    grouped: dict[Any, list[Row]] = defaultdict(list)
    for row in rows:
        grouped[row[key]].append(row)
    return grouped


def _in_window(name: str, rows: Iterable[Row], column: str = "signal_session") -> None:
    for row in rows:
        if not WINDOW_START <= row[column] <= WINDOW_END:
            raise ExportError(f"{name}: out-of-scope signal session {row[column].isoformat()}")


def _sensor_index(
    payload_rows: Sequence[Row], sensor_rows: Sequence[Row]
) -> tuple[dict[str, list[Row]], dict[tuple[date, str], set[tuple[str, ...]]]]:
    payloads: dict[str, list[Row]] = defaultdict(list)
    for row in payload_rows:
        payloads[row["symbol"]].append(row)
    hashes: dict[tuple[date, str], set[tuple[str, ...]]] = defaultdict(set)
    for row in sensor_rows:
        if row["symbol"] not in SENSORS:
            raise ExportError(f"sensor evaluation for a non-sensor symbol: {row['symbol']}")
        hashes[(row["signal_session"], row["symbol"])].add(tuple(row["bar_content_hashes"]))
    return payloads, hashes


def _c2_counts_projection(
    attribution: Attribution, export_counts: Mapping[tuple[date, str], Row]
) -> dict[str, Any]:
    """D, read (b): the full export's two counts are kept as exported coverage.

    Read (b) sees only the projection, so it recomputes eligible-by-cut and compares that
    count with the full export's eligible-by-cut. It never compares its projected matching
    count with the full archive's matching count: the difference is reported as matching
    payloads not in the projection (projected out), apart from any genuine discrepancy.
    """
    exported = export_counts[(attribution.session, attribution.symbol)]
    return {
        "export_matching_request_payloads": exported["matching_request_payloads"],
        "export_eligible_by_cut": exported["eligible_by_cut"],
        "projected_matching_request_payloads": attribution.matching,
        "eligible_by_cut": attribution.eligible,
        "eligible_count_differs": exported["eligible_by_cut"] != attribution.eligible,
        "matching_payloads_not_in_projection": (
            exported["matching_request_payloads"] - attribution.matching
        ),
        "integrity_failures": attribution.integrity_failures,
        "normalized": attribution.normalized,
        "distinct_admissible_inputs": len(attribution.histories),
        "unknown_reason": attribution.unknown_reason,
    }


def _check_strategy_identity(name: str, rows: Iterable[Row]) -> None:
    """F1: every evaluation or candidate row belongs to the registered Champion strategy."""
    for row in rows:
        if row["strategy_id"] != STRATEGY_ID:
            raise ExportError(f"{name}: strategy_id is not {STRATEGY_ID}")


def _check_counts_rows(name: str, rows: Sequence[Row], window: Sequence[date]) -> None:
    _in_window(name, rows)
    for row in rows:
        if row["symbol"] not in SENSORS:
            raise ExportError(f"{name}: non-sensor symbol {row['symbol']}")
        if row["matching_request_payloads"] < 0 or row["eligible_by_cut"] < 0:
            raise ExportError(f"{name}: negative count")
    if {(r["signal_session"], r["symbol"]) for r in rows} != {
        (d, s) for d in window for s in SENSORS
    }:
        raise ExportError(f"{name}: one row per window session and sensor is required")


MISSING_BAR = "missing valid complete forward bar"
DEPARTURE = "dated universe departure"
BOTH = "missing bar and dated departure"
UNRESOLVED_MEMBERSHIP = "unresolved membership evidence"


def _check_forward_evidence(
    candidates: Sequence[Row],
    forward: Mapping[str, list[Row]],
    membership: Mapping[str, list[Row]],
    calendar: Calendar,
) -> None:
    """F4: exactly one forward-availability and one membership record for every candidate and
    every forward session through the cutoff, dated and indexed as E3 gives them."""
    for row in candidates:
        expected: list[tuple[int, date]] = []
        for index in range(1, max(HORIZONS) + 1):
            session = calendar.after(row["signal_session"], index)
            if session is None or session > OUTCOME_CUTOFF:
                break
            expected.append((index, session))
        eid = row["evaluation_id"]
        found = sorted((f["forward_index"], f["session_date"]) for f in forward.get(eid, []))
        if found != expected:
            raise ExportError(
                "e6_forward_bars.jsonl: forward records do not match the E3 forward sessions"
            )
        dates = sorted(m["session_date"] for m in membership.get(eid, []))
        if dates != [d for _, d in expected]:
            raise ExportError(
                "e6_membership.jsonl: membership records do not match the E3 forward sessions"
            )


def _forward_flags(
    forward: Sequence[Row], membership: Sequence[Row], horizon: int, horizon_session: date | None
) -> tuple[bool, bool, bool]:
    """Observed coverage evidence through the horizon; never a cause of a missing outcome.

    Missing bar: any of the first h forward sessions lacks a valid complete bar (the
    materializer stops at the first gap). Departure: dated evidence of non-membership on a
    session through the horizon session. Unresolved: a membership record with null evidence.
    """
    missing = any(not f["valid_complete_bar"] for f in forward if f["forward_index"] <= horizon)
    through = [
        m
        for m in membership
        if horizon_session is not None and m["session_date"] <= horizon_session
    ]
    departure = any(m["is_member"] is False for m in through)
    unresolved = any(m["is_member"] is None for m in through)
    return missing, departure, unresolved


def _count_flags(counter: Counter[str], total: str, flags: tuple[bool, bool, bool]) -> None:
    missing, departure, unresolved = flags
    counter[total] += 1
    counter[MISSING_BAR] += missing
    counter[DEPARTURE] += departure
    counter[BOTH] += missing and departure
    counter[UNRESOLVED_MEMBERSHIP] += unresolved


@dataclass(slots=True)
class ReadA:
    sessions: dict[date, SessionOrder]
    observations: list[Observation]
    coverage: dict[str, Any]
    recompute: dict[str, dict[str, str]]  # evaluation_id -> component -> state
    signs: dict[date, str]
    completeness: dict[date, str]


def build_read_a(files: Mapping[str, list[Row]]) -> ReadA:
    calendar = Calendar(files["e3_calendar.jsonl"])
    _validate_calendar(calendar, last=OUTCOME_CUTOFF, name="e3_calendar.jsonl")
    _validate_outcome_cutoff(calendar, name="e3_calendar.jsonl")
    window = calendar.window()
    candidates = files["e1_candidates.jsonl"]
    evaluations = files["e5_evaluations.jsonl"]
    _check_strategy_identity("e1_candidates.jsonl", candidates)
    _check_strategy_identity("e5_evaluations.jsonl", evaluations)
    for name, rows in (
        ("e1_candidates.jsonl", candidates),
        ("e5_evaluations.jsonl", evaluations),
        ("e5_expected_members.jsonl", files["e5_expected_members.jsonl"]),
        ("e5_sensor_evaluations.jsonl", files["e5_sensor_evaluations.jsonl"]),
        ("e5_session_releases.jsonl", files["e5_session_releases.jsonl"]),
        ("e5_activation.jsonl", files["e5_activation.jsonl"]),
        ("e3_cut_times.jsonl", files["e3_cut_times.jsonl"]),
    ):
        _in_window(name, rows)
    for row in evaluations:
        if row["signal_session"] not in calendar.index:
            raise ExportError("e5_evaluations.jsonl: signal session not in the calendar")
    _check_counts_rows(
        "e4_sensor_request_counts.jsonl", files["e4_sensor_request_counts.jsonl"], window
    )
    for name in ("e5_session_releases.jsonl", "e5_activation.jsonl"):
        if [row["signal_session"] for row in files[name]] != list(window):
            raise ExportError(f"{name}: one row per window signal session is required")

    # Export consistency: E1 is exactly the candidate-present E5 evaluations.
    by_id = {row["evaluation_id"]: row for row in evaluations}
    shared = (
        "signal_session", "instrument_id", "symbol", "status", "created_at", "strategy_id",
        "strategy_version", "parameter_hash", "code_hash",
    )
    for row in candidates:
        source = by_id.get(row["evaluation_id"])
        if source is None or not source["candidate_present"]:
            raise ExportError("e1_candidates.jsonl: candidate missing from e5_evaluations.jsonl")
        if any(row[column] != source[column] for column in shared):
            raise ExportError("e1_candidates.jsonl: candidate disagrees with e5_evaluations.jsonl")
    candidate_ids = {row["evaluation_id"] for row in candidates}
    if {r["evaluation_id"] for r in evaluations if r["candidate_present"]} != candidate_ids:
        raise ExportError("e5_evaluations.jsonl: candidate-present evaluation missing from E1")
    for name, column in (
        ("e2_outcomes.jsonl", "evaluation_id"),
        ("e6_candidate_bars.jsonl", "evaluation_id"),
        ("e6_forward_bars.jsonl", "evaluation_id"),
        ("e6_membership.jsonl", "evaluation_id"),
    ):
        if any(row[column] not in candidate_ids for row in files[name]):
            raise ExportError(f"{name}: row of an evaluation outside E1")
    forward = _group_rows(files["e6_forward_bars.jsonl"], "evaluation_id")
    membership = _group_rows(files["e6_membership.jsonl"], "evaluation_id")
    _check_forward_evidence(candidates, forward, membership, calendar)
    release_rows = {row["signal_session"]: row for row in files["e5_session_releases.jsonl"]}

    evaluations_by_session = _group_rows(evaluations, "signal_session")
    candidates_by_session = _group_rows(candidates, "signal_session")
    expected_by_session: dict[date, set[str]] = defaultdict(set)
    for row in files["e5_expected_members.jsonl"]:
        expected_by_session[row["signal_session"]].add(_norm(row["symbol"]))
    conflicts = files["e5_conflict_events.jsonl"]
    payloads, sensor_hashes = _sensor_index(
        files["e4_sensor_payloads.jsonl"], files["e5_sensor_evaluations.jsonl"]
    )
    export_counts = {
        (r["signal_session"], r["symbol"]): r for r in files["e4_sensor_request_counts.jsonl"]
    }

    sessions: dict[date, SessionOrder] = {}
    signs: dict[date, str] = {}
    completeness: dict[date, str] = {}
    qqq_attributions: dict[date, Attribution] = {}
    for session in window:
        session_evaluations = evaluations_by_session.get(session, [])
        session_candidates = candidates_by_session.get(session, [])
        sessions[session] = verify_session_order(
            session=session,
            evaluations=session_evaluations,
            expected=expected_by_session.get(session),
            candidates=session_candidates,
            conflicts=conflicts,
            calendar=calendar,
        )
        newest = max((r["created_at"] for r in session_evaluations), default=None)
        attribution = attribute_sensor(
            symbol="QQQ",
            session=session,
            calendar=calendar,
            payloads=payloads.get("QQQ", []),
            newest_evaluation=newest,
            sensor_hashes=sensor_hashes.get((session, "QQQ"), set()),
        )
        qqq_attributions[session] = attribution
        signs[session] = qqq_return_sign(attribution)
        release = release_rows.get(session)
        if release is None or release["release"] is None or any(
            c["universe_version"] != release["release_key"] for c in session_candidates
        ):
            completeness[session] = COMPLETENESS_UNKNOWN
        else:
            completeness[session] = (
                COMPLETE if research_population_complete(release["release"]) else INCOMPLETE
            )

    # C1 recomputation.
    versions_by_evaluation = _group_rows(files["e6_candidate_bars.jsonl"], "evaluation_id")
    recompute: dict[str, dict[str, str]] = {}
    input_unknown_reasons: Counter[str] = Counter()
    for row in candidates:
        bars, reasons = recover_candidate_bars(
            row, versions_by_evaluation.get(row["evaluation_id"], []), calendar
        )
        for reason in reasons:
            input_unknown_reasons[f"candidate bars: {reason}"] += 1
        qqq = qqq_priority_bars(qqq_attributions[row["signal_session"]])
        if qqq is None:
            input_unknown_reasons["QQQ input not uniquely attributed"] += 1
        recompute[row["evaluation_id"]] = recompute_priority(
            row, stored_components(row["priority"]), bars, qqq, calendar
        )

    # P6 outcome states.
    ignored_after_cutoff = 0
    outcome_rows: dict[tuple[str, int], list[Row]] = defaultdict(list)
    unregistered_horizon_rows = 0
    for row in files["e2_outcomes.jsonl"]:
        if row["observed_through_session"] > OUTCOME_CUTOFF:
            ignored_after_cutoff += 1
            continue
        if row["horizon_sessions"] not in HORIZONS:
            unregistered_horizon_rows += 1
            continue
        outcome_rows[(row["evaluation_id"], row["horizon_sessions"])].append(row)

    observations: list[Observation] = []
    faults: Counter[str] = Counter()
    not_applicable_with_rows = 0
    forward_evidence: dict[int, dict[str, Counter[str]]] = {
        h: defaultdict(Counter) for h in HORIZONS
    }
    skipped_evidence: dict[int, dict[str, Counter[str]]] = {
        h: defaultdict(Counter) for h in HORIZONS
    }
    for row in candidates:
        session = row["signal_session"]
        order = sessions[session]
        for horizon in HORIZONS:
            rows = outcome_rows.get((row["evaluation_id"], horizon), [])
            state = outcome_state(row, horizon, rows, calendar)
            if state.state == NOT_APPLICABLE and rows:
                not_applicable_with_rows += len(rows)
            if state.fault is not None:
                faults[state.fault] += 1
            flags = _forward_flags(
                forward.get(row["evaluation_id"], []),
                membership.get(row["evaluation_id"], []),
                horizon,
                calendar.after(session, horizon),
            )
            if state.state in (PRESENT, UNAVAILABLE):
                _count_flags(forward_evidence[horizon][state.state], "mature candidates", flags)
            if row["status"] == "CAPACITY_SKIPPED":
                _count_flags(skipped_evidence[horizon][state.state], "observations", flags)
            observations.append(
                Observation(
                    evaluation_id=row["evaluation_id"],
                    session=session,
                    horizon=horizon,
                    state=state.state,
                    close_return=state.close_return,
                    status=row["status"],
                    status_label=status_label(row),
                    group=order.groups.get(row["evaluation_id"]) if order.verified else None,
                    sector=sector_label(row),
                    sign=signs[session],
                    period=WIDE if session >= WIDE_PERIOD_FROM else LEGACY,
                    completeness=completeness[session],
                )
            )

    coverage = _coverage_a(
        window=window,
        sessions=sessions,
        candidates=candidates,
        observations=observations,
        recompute=recompute,
        input_unknown_reasons=input_unknown_reasons,
        signs=signs,
        completeness=completeness,
        qqq_attributions=qqq_attributions,
        export_counts=export_counts,
        sign_differs=_sign_differs_across_versions(window, calendar, files["e4_sensor_bars.jsonl"]),
        ignored_after_cutoff=ignored_after_cutoff,
        unregistered_horizon_rows=unregistered_horizon_rows,
        not_applicable_with_rows=not_applicable_with_rows,
        faults=faults,
        forward_evidence=forward_evidence,
        skipped_evidence=skipped_evidence,
        activation=files["e5_activation.jsonl"],
        cut_times=files["e3_cut_times.jsonl"],
    )
    return ReadA(sessions, observations, coverage, recompute, signs, completeness)


def _sign_differs_across_versions(
    window: Sequence[date], calendar: Calendar, bars: Sequence[Row]
) -> dict[str, int]:
    """P5 coverage: sessions whose sign would differ across all stored QQQ versions."""
    closes: dict[date, set[Decimal]] = defaultdict(set)
    for row in bars:
        if (
            row["symbol"] == "QQQ"
            and row["provider"] == MASSIVE_PROVIDER
            and row["adjustment_basis"] == BAR_ADJUSTMENT_BASIS
        ):
            closes[row["session_date"]].add(row["close"])
    differs = without = 0
    for session in window:
        aligned = calendar.ending(session, PRIORITY_SESSIONS)
        start = None if aligned is None else aligned[0].session_date
        if start is None or not closes.get(session) or not closes.get(start):
            without += 1
            continue
        signs = {_sign(e / b - Decimal(1)) for e in closes[session] for b in closes[start]}
        differs += len(signs) > 1
    return {"sessions_sign_differs": differs, "sessions_without_stored_versions": without}


def _coverage_a(**k: Any) -> dict[str, Any]:
    sessions: dict[date, SessionOrder] = k["sessions"]
    candidates: list[Row] = k["candidates"]
    observations: list[Observation] = k["observations"]
    recompute: dict[str, dict[str, str]] = k["recompute"]
    with_evaluations = [s for s in sessions.values() if s.evaluations]
    not_verified = Counter(s.reason for s in sessions.values() if s.evaluations and not s.verified)
    states: dict[str, dict[str, int]] = {}
    for horizon in HORIZONS:
        counts = Counter(o.state for o in observations if o.horizon == horizon)
        states[str(horizon)] = {state: counts.get(state, 0) for state in OUTCOME_STATES}
    components = {
        component: {
            state: sum(1 for v in recompute.values() if v[component] == state)
            for state in RECOMPUTE_STATES
        }
        for component in COMPONENTS
    }
    sizes = Counter(
        "0" if s.candidates == 0 else "1-2" if s.candidates < 3 else "3+"
        for s in with_evaluations
    )
    populations = Counter(
        (WIDE if d >= WIDE_PERIOD_FROM else LEGACY, k["completeness"][d])
        for d, s in sessions.items()
        if s.evaluations
    )
    qqq: list[Attribution] = list(k["qqq_attributions"].values())
    export_counts = k["export_counts"]
    # D: read (a) holds the full request population, so both export counts are compared,
    # each reported on its own.
    matching_mismatch = sum(
        1
        for a in qqq
        if export_counts[(a.session, "QQQ")]["matching_request_payloads"] != a.matching
    )
    eligible_mismatch = sum(
        1 for a in qqq if export_counts[(a.session, "QQQ")]["eligible_by_cut"] != a.eligible
    )

    def period_of(d: date) -> str:
        return WIDE if d >= WIDE_PERIOD_FROM else LEGACY

    order_by_period = {
        period: {
            "sessions_with_evaluations": sum(
                1 for d, s in sessions.items() if s.evaluations and period_of(d) == period
            ),
            "verified": sum(
                1 for d, s in sessions.items() if s.verified and period_of(d) == period
            ),
            "not_verified_by_first_reason": dict(
                sorted(
                    Counter(
                        s.reason
                        for d, s in sessions.items()
                        if s.evaluations and not s.verified and period_of(d) == period
                    ).items()
                )
            ),
            "candidates_in_verified_sessions": sum(
                s.candidates for d, s in sessions.items() if s.verified and period_of(d) == period
            ),
            "candidates_in_not_verified_sessions": sum(
                s.candidates
                for d, s in sessions.items()
                if s.evaluations and not s.verified and period_of(d) == period
            ),
        }
        for period in PERIODS
    }
    return {
        "calendar_sessions_in_window": len(k["window"]),
        "sessions_with_evaluations": len(with_evaluations),
        "sessions_without_evaluation": len(sessions) - len(with_evaluations),
        "sessions_with_zero_candidates": sum(1 for s in with_evaluations if s.candidates == 0),
        "sessions_by_candidate_count": {key: sizes.get(key, 0) for key in ("0", "1-2", "3+")},
        "order": {
            "verified": sum(1 for s in sessions.values() if s.verified),
            "not_verified_by_first_reason": dict(sorted(not_verified.items())),
            "rank_check_uninformative": sum(
                1 for s in sessions.values() if s.rank_check == "uninformative"
            ),
            "verified_with_later_evaluation_input_conflict_reported": sum(
                1 for s in sessions.values() if s.verified and s.later_conflicts
            ),
            "candidates_in_verified_sessions": sum(
                s.candidates for s in sessions.values() if s.verified
            ),
            "candidates_in_not_verified_sessions": sum(
                s.candidates for s in sessions.values() if s.evaluations and not s.verified
            ),
        },
        "order_by_period": order_by_period,
        "research_population_by_period": {
            period: {
                c: populations.get((period, c), 0) for c in COMPLETENESS
            }
            for period in PERIODS
        },
        "candidates_total": len(candidates),
        "candidates_by_status": dict(sorted(Counter(r["status"] for r in candidates).items())),
        "candidates_by_status_label": dict(
            sorted(Counter(status_label(r) for r in candidates).items())
        ),
        "outcome_states_by_horizon": states,
        "outcome_data_faults_by_reason": dict(sorted(k["faults"].items())),
        "outcome_rows_ignored_after_cutoff": k["ignored_after_cutoff"],
        "outcome_rows_unregistered_horizon": k["unregistered_horizon_rows"],
        "outcome_rows_on_not_applicable_candidates": k["not_applicable_with_rows"],
        "forward_evidence_by_horizon": {
            str(h): {state: dict(sorted(c.items())) for state, c in sorted(v.items())}
            for h, v in k["forward_evidence"].items()
        },
        "capacity_skipped_forward_evidence_by_horizon": {
            str(h): {state: dict(sorted(c.items())) for state, c in sorted(v.items())}
            for h, v in k["skipped_evidence"].items()
        },
        "priority_recomputation": components,
        "priority_input_unknown_reasons": dict(sorted(k["input_unknown_reasons"].items())),
        "qqq_sign_sessions": {
            sign: sum(
                1 for d, s in k["signs"].items() if s == sign and sessions[d].evaluations
            )
            for sign in SIGNS
        },
        "qqq_sign_unknown_reasons": dict(
            sorted(
                Counter(
                    a.unknown_reason or "admissible endpoint pairings disagree"
                    for a in qqq
                    if k["signs"][a.session] == UNKNOWN and sessions[a.session].evaluations
                ).items()
            )
        ),
        "qqq_sign_differs_across_stored_versions": k["sign_differs"],
        "qqq_c2_counts": {
            "matching_request_payloads": sum(a.matching for a in qqq),
            "eligible_by_cut": sum(a.eligible for a in qqq),
            "integrity_failures": sum(a.integrity_failures for a in qqq),
            "integrity_failures_by_session": {
                a.session: a.integrity_failures for a in qqq if a.integrity_failures
            },
            "normalized": sum(a.normalized for a in qqq),
            "sessions_by_distinct_admissible_inputs": dict(
                sorted(Counter(str(len(a.histories)) for a in qqq).items())
            ),
            "sessions_where_matching_count_differs": matching_mismatch,
            "sessions_where_eligible_count_differs": eligible_mismatch,
        },
        "activation_operating_states": dict(
            sorted(Counter(str(r["operating_state"]) for r in k["activation"]).items())
        ),
        "sessions_with_recorded_cut_times": len({r["signal_session"] for r in k["cut_times"]}),
    }


def _status_side(name: str) -> Callable[[Observation], bool]:
    return lambda o: o.status == name


def _group_side(label: str) -> Callable[[Observation], bool]:
    return lambda o: o.group == label


def tables_a(read: ReadA) -> dict[str, list[dict[str, Any]]]:
    verified = [o for o in read.observations if o.group is not None]
    status = ("admission_status", lambda o: o.status_label, lambda v: (0, v))
    group = ("priority_group", lambda o: o.group, _GROUP_ORDER)
    return {
        "T1_priority_group": grouped_table(verified, [group]),
        "T2_admission_status": grouped_table(read.observations, [status]),
        "T3_priority_group_by_admission_status": grouped_table(verified, [group, status]),
        "T4_sector": grouped_table(
            read.observations, [("sector", lambda o: o.sector, lambda v: (0, v))]
        ),
        "T5_paired_accepted_minus_capacity_skipped": paired_table(
            read.observations, _status_side("ACCEPTED"), _status_side("CAPACITY_SKIPPED"),
            ("ACCEPTED", "CAPACITY_SKIPPED"),
        ),
        "T6_paired_third0_minus_third2": paired_table(
            verified, _group_side(GROUP_LABELS[0]), _group_side(GROUP_LABELS[2]),
            (GROUP_LABELS[0], GROUP_LABELS[2]),
        ),
    }


# ================================================================================= read (b)


def _check_projection_payloads(
    rows: Sequence[Row], newest: Mapping[date, datetime]
) -> None:
    """C5: refuse any payload out of scope (see the schema docstring)."""
    for row in rows:
        request = row["payload"].get("request")
        if row["symbol"] not in SENSORS or not isinstance(request, dict):
            raise ExportError("b_e4_sensor_payloads.jsonl: out-of-scope payload")
        if request.get("symbol") != row["symbol"]:
            raise ExportError("b_e4_sensor_payloads.jsonl: symbol differs from its request")
        try:
            end = sc.parse_date(request.get("end"))
        except ValueError as error:
            raise ExportError("b_e4_sensor_payloads.jsonl: request end unreadable") from error
        if not WINDOW_START <= end <= WINDOW_END or end not in newest:
            raise ExportError("b_e4_sensor_payloads.jsonl: out-of-scope payload end session")
        if row["retrieved_at"] > newest[end]:
            raise ExportError("b_e4_sensor_payloads.jsonl: payload retrieved after its cut")
        response = row["payload"].get("response")
        results = response.get("results") if isinstance(response, dict) else None
        for item in results if isinstance(results, list) else []:
            try:
                stamp = massive_bar_stamp(item["t"]) if isinstance(item, dict) else None
            except (KeyError, TypeError, ValueError, OverflowError):
                continue
            if stamp is not None and stamp.session_date > WINDOW_END:
                raise ExportError("b_e4_sensor_payloads.jsonl: sensor observation after cutoff")


@dataclass(slots=True)
class ReadB:
    rows: list[dict[str, Any]]
    stored: dict[date, StoredRegime]
    r1: dict[date, str | None]
    r2: dict[date, R2Result]
    drawdowns: dict[date, Drawdown]
    attributions: dict[date, dict[str, Attribution]]


def build_read_b(files: Mapping[str, list[Row]]) -> ReadB:
    calendar = Calendar(files["b_e3_calendar.jsonl"])
    _validate_calendar(calendar, last=WINDOW_END, name="b_e3_calendar.jsonl")
    window = calendar.window()
    evaluations = files["b_e5_evaluations.jsonl"]
    _check_strategy_identity("b_e5_evaluations.jsonl", evaluations)
    _in_window("b_e5_evaluations.jsonl", evaluations)
    _in_window("b_e5_sensor_evaluations.jsonl", files["b_e5_sensor_evaluations.jsonl"])
    _check_counts_rows(
        "b_e4_sensor_request_counts.jsonl", files["b_e4_sensor_request_counts.jsonl"], window
    )
    by_session = _group_rows(evaluations, "signal_session")
    newest = {d: max(r["created_at"] for r in rows) for d, rows in by_session.items()}
    _check_projection_payloads(files["b_e4_sensor_payloads.jsonl"], newest)
    payloads, sensor_hashes = _sensor_index(
        files["b_e4_sensor_payloads.jsonl"], files["b_e5_sensor_evaluations.jsonl"]
    )
    export_counts = {
        (r["signal_session"], r["symbol"]): r for r in files["b_e4_sensor_request_counts.jsonl"]
    }
    result = ReadB([], {}, {}, {}, {}, {})
    for session in window:
        rows = by_session.get(session, [])
        stored = stored_regime(session, rows, calendar)
        attributions = {
            symbol: attribute_sensor(
                symbol=symbol,
                session=session,
                calendar=calendar,
                payloads=payloads.get(symbol, []),
                newest_evaluation=newest.get(session),
                sensor_hashes=sensor_hashes.get((session, symbol), set()),
            )
            for symbol in SENSORS
        }
        r1 = (
            r1_effective([o["raw_regime"] for o in stored.history])
            if stored.history is not None
            else None
        )
        r2 = r2_regime(attributions)
        drawdown = qqq_drawdown(attributions["QQQ"], session)
        result.stored[session] = stored
        result.r1[session] = r1
        result.r2[session] = r2
        result.drawdowns[session] = drawdown
        result.attributions[session] = attributions
        last = stored.history[-1] if stored.history else None
        result.rows.append(
            {
                "signal_session": session,
                "evaluations": len(rows),
                "stored_status": stored.status,
                "stored_distinct_records": stored.distinct_records,
                "predicates": UNKNOWN if last is None else last["predicates"],
                "raw_score": UNKNOWN if last is None else last["score"],
                "raw_regime": UNKNOWN if last is None else last["raw_regime"],
                "effective_regime": stored.effective or UNKNOWN,
                "r1_effective": (
                    UNKNOWN if stored.history is None else (r1 or "NONE CONFIRMED")
                ),
                "r2_status": "UNKNOWN" if r2.history is None else "COMPUTED",
                "r2_unknown_reason": r2.unknown_reason,
                "r2_last_predicates": None if r2.history is None else r2.history[-1]["predicates"],
                "r2_effective": (
                    UNKNOWN if r2.history is None else (r2.effective or "NONE CONFIRMED")
                ),
                "qqq_drawdown": (
                    UNKNOWN
                    if drawdown.lower is None
                    else drawdown.point
                    if drawdown.point is not None
                    else "BOUNDS"
                ),
                "qqq_drawdown_lower": drawdown.lower,
                "qqq_drawdown_upper": drawdown.upper,
                "qqq_drawdown_unknown_reason": drawdown.unknown_reason,
                "c2": {
                    s: _c2_counts_projection(a, export_counts) for s, a in attributions.items()
                },
            }
        )
    return result


def _summary(values: Sequence[Decimal]) -> dict[str, Any]:
    if not values:
        return {"sessions": 0}
    return {
        "sessions": len(values),
        "minimum": min(values),
        "median": median(values),
        "maximum": max(values),
    }


def summary_b(read: ReadB) -> dict[str, Any]:
    window = sorted(read.stored)
    by_regime: dict[str, list[date]] = defaultdict(list)
    for d in window:
        stored = read.stored[d]
        by_regime[stored.effective if stored.status == "VALID" and stored.effective else UNKNOWN]\
            .append(d)
    drawdown_by_regime = {}
    for regime in (*REGIMES, UNKNOWN):
        dates = by_regime.get(regime, [])
        points = [read.drawdowns[d].point for d in dates if read.drawdowns[d].point is not None]
        bounded = [
            read.drawdowns[d]
            for d in dates
            if read.drawdowns[d].point is None and read.drawdowns[d].lower is not None
        ]
        drawdown_by_regime[regime] = {
            "sessions": len(dates),
            "point_drawdown": _summary([p for p in points if p is not None]),
            "bounded_sessions": len(bounded),
            "lower_bound": _summary([b.lower for b in bounded if b.lower is not None]),
            "upper_bound": _summary([b.upper for b in bounded if b.upper is not None]),
            "unknown_sessions": sum(1 for d in dates if read.drawdowns[d].lower is None),
        }
    with_evaluations = [d for d in window if read.stored[d].status != "NO EVALUATION"]
    valid = [d for d in window if read.stored[d].status == "VALID"]
    r2_known = [d for d in valid if read.r2[d].history is not None]
    r2_history_differs = [d for d in r2_known if read.r2[d].history != read.stored[d].history]
    r2_effective_differs = [d for d in r2_known if read.r2[d].effective != read.stored[d].effective]
    raw_vs_effective = sum(
        1
        for d in valid
        if (history := read.stored[d].history) is not None
        and history[-1]["raw_regime"] != read.stored[d].effective
    )
    c2: dict[str, Any] = {}
    for symbol in SENSORS:
        items = [read.attributions[d][symbol] for d in window]
        counts = [row["c2"][symbol] for row in read.rows]
        c2[symbol] = {
            "export_matching_request_payloads": sum(
                c["export_matching_request_payloads"] for c in counts
            ),
            "export_eligible_by_cut": sum(c["export_eligible_by_cut"] for c in counts),
            "projected_matching_request_payloads": sum(a.matching for a in items),
            "eligible_by_cut": sum(a.eligible for a in items),
            "integrity_failures": sum(a.integrity_failures for a in items),
            "normalized": sum(a.normalized for a in items),
            "sessions_by_distinct_admissible_inputs": dict(
                sorted(Counter(str(len(a.histories)) for a in items).items())
            ),
            # D: a genuine count discrepancy, reported apart from projected-out responses.
            "sessions_where_eligible_count_differs": sum(
                1 for c in counts if c["eligible_count_differs"]
            ),
            "matching_payloads_not_in_projection": sum(
                c["matching_payloads_not_in_projection"] for c in counts
            ),
            "sessions_with_matching_payloads_not_in_projection": sum(
                1 for c in counts if c["matching_payloads_not_in_projection"]
            ),
        }
    return {
        "calendar_sessions_in_window": len(window),
        "sessions_without_evaluation": len(window) - len(with_evaluations),
        "sessions_by_stored_status": dict(
            sorted(Counter(read.stored[d].status for d in window).items())
        ),
        "sessions_by_stored_effective_regime": {
            regime: len(by_regime.get(regime, [])) for regime in (*REGIMES, UNKNOWN)
        },
        "qqq_drawdown_by_stored_effective_regime": drawdown_by_regime,
        "sessions_raw_differs_from_effective": {
            "sessions": raw_vs_effective,
            "comparable_sessions": len(valid),
        },
        "disagreements": {
            "within_session_stored": {
                "sessions": sum(1 for d in window if read.stored[d].status == "DISAGREEMENT"),
                "comparable_sessions": len(with_evaluations),
                "unavailable_sessions": len(window) - len(with_evaluations),
            },
            "r1_vs_stored_effective": {
                "sessions": sum(1 for d in valid if read.r1[d] != read.stored[d].effective),
                "comparable_sessions": len(valid),
                "unavailable_sessions": len(window) - len(valid),
            },
            "r2_vs_stored": {
                "sessions": len(set(r2_history_differs) | set(r2_effective_differs)),
                "history_differs": len(r2_history_differs),
                "effective_differs": len(r2_effective_differs),
                "comparable_sessions": len(r2_known),
                "unavailable_sessions": len(window) - len(r2_known),
            },
        },
        "c2_counts": c2,
        "c2_integrity_failures_total": sum(c2[s]["integrity_failures"] for s in SENSORS),
    }


# ==================================================================================== output


def _jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return value


CODE_FILES = ("cp13_schema.py", "cp13_diagnostics.py")


def _provenance(manifest: Mapping[str, Any], names: Sequence[str]) -> dict[str, Any]:
    here = Path(__file__).resolve().parent
    return {
        "registration": "CP1-3 a/b read plan, docs/reviews/2026-12-14-cp1-3-read-plan.md",
        "schema_version": manifest["schema_version"],
        "snapshot_utc": manifest["snapshot_utc"],
        "planned_extraction_utc": manifest["planned_extraction_utc"],
        "query_commit": manifest["query_commit"],
        "files_opened": {name: manifest["files"][name] for name in names},
        "analysis_code_sha256": {
            name: sc.sha256_file(here / name) for name in CODE_FILES
        },
        "constants": {
            "window": [WINDOW_START, WINDOW_END],
            "outcome_cutoff": OUTCOME_CUTOFF,
            "wide_period_from": WIDE_PERIOD_FROM,
            "sector_stored_from": SECTOR_STORED_FROM,
            "running_high_anchor": RUNNING_HIGH_ANCHOR,
            "horizons": list(HORIZONS),
            "statistics_floor": STATISTICS_FLOOR,
        },
    }


def _fmt(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        return json.dumps(_jsonable(value), sort_keys=True)
    return str(_jsonable(value))


def _markdown_table(rows: Sequence[Mapping[str, Any]]) -> list[str]:
    if not rows:
        return ["(no cells)", ""]
    headers: list[str] = []
    for row in rows:
        for key in row:
            if key not in headers:
                headers.append(key)
    lines = ["| " + " | ".join(headers) + " |", "|" + "---|" * len(headers)]
    for row in rows:
        lines.append("| " + " | ".join(_fmt(row.get(h)) for h in headers) + " |")
    return [*lines, ""]


def _flatten_cell(cell: Mapping[str, Any]) -> dict[str, Any]:
    flat = {k: v for k, v in cell.items() if k != "statistics"}
    stats = cell.get("statistics")
    if isinstance(stats, dict):
        flat.update(stats)
    else:
        flat["statistics"] = stats
    return flat


def _markdown_dict(title: str, data: Mapping[str, Any]) -> list[str]:
    lines = [f"## {title}", ""]
    lines += [f"- {key}: {_fmt(value)}" for key, value in data.items()]
    return [*lines, ""]


def render_markdown(read: str, result: Mapping[str, Any]) -> str:
    lines = [f"# CP1-3 read ({read}) result", ""]
    lines += _markdown_dict("Provenance", result["provenance"])
    if read == "a":
        lines += _markdown_dict("Coverage", result["coverage"])
        for name, table in result["tables"].items():
            lines += [f"## {name}", ""]
            lines += _markdown_table([_flatten_cell(cell) for cell in table])
    else:
        lines += _markdown_dict("Summary", result["summary"])
        lines += ["## Sessions", ""]
        lines += _markdown_table(
            [{k: v for k, v in row.items() if k != "c2"} for row in result["sessions"]]
        )
    return "\n".join(lines)


def _write(out_dir: Path, read: str, result: dict[str, Any]) -> tuple[Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / f"cp13_{read}_result.json"
    md_path = out_dir / f"cp13_{read}_result.md"
    if json_path.exists() or md_path.exists():
        raise ExportError(f"read ({read}) result already exists in {out_dir}; one read only")
    data = _jsonable(result)
    json_path.write_text(json.dumps(data, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    md_path.write_text(render_markdown(read, data) + "\n", encoding="utf-8")
    return json_path, md_path


def run_read_a(export_dir: Path, out_dir: Path) -> tuple[Path, Path]:
    manifest, files = sc.load_export(export_dir, sc.READ_A_FILES)
    read = build_read_a(files)
    result = {
        "read": "a",
        "provenance": _provenance(manifest, sc.READ_A_FILES),
        "coverage": read.coverage,
        "tables": tables_a(read),
    }
    return _write(out_dir, "a", result)


def run_read_b(export_dir: Path, out_dir: Path) -> tuple[Path, Path]:
    manifest, files = sc.load_export(export_dir, sc.READ_B_FILES)
    read = build_read_b(files)
    result = {
        "read": "b",
        "provenance": _provenance(manifest, sc.READ_B_FILES),
        "summary": summary_b(read),
        "sessions": read.rows,
    }
    return _write(out_dir, "b", result)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("read", choices=("a", "b"))
    parser.add_argument("--export", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        paths = (run_read_a if args.read == "a" else run_read_b)(args.export, args.out)
    except ExportError as error:
        raise SystemExit(f"CP1-3 read ({args.read}) stopped before any table: {error}") from None
    print("\n".join(str(path) for path in paths))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
