"""Paper execution-evidence ledger (P-04 / W-15): does implementation consume the edge?

Read-only. For every Champion Paper plan published in a date range (America/New_York
date of ``published_at``) this module builds one ledger row that links the plan, its
5-minute activation observation buckets, the entry claim, Paper fills, the exit and
the daily-bar replay of the same plan, and assigns exactly one terminal category:

- ``NEVER_TRIGGERED``: expired unsubmitted, observed, never ELIGIBLE and never blocked.
- ``CANCELLED_BEFORE_SUBMISSION``: permanently canceled with an audited reason, no ENTRY intent.
- ``CLAIM_BLOCKED``: expired unsubmitted after an entry gate or the atomic claim blocked it.
- ``FILLED_OPEN``: entry filled, no CLOSED exit event at ``as_of``.
- ``FILLED_CLOSED``: entry and exit fills reconcile and the exit journal is CLOSED.
- ``EXPIRED``: the window or the entry order ended unfilled for another reason
  (ELIGIBLE but never claimed, or a submitted entry order that ended unfilled).

A plan whose facts do not fit exactly one category is ``UNRECONCILED`` with the
reason. The ledger passes reconciliation only when 100 % of its plans are classified.
A plan whose validity window is still open at ``as_of`` (unsubmitted, or claimed and
not yet filled) is not terminal yet: it is listed as ``open_window_excluded`` and is
not part of the ledger.

Every missing input is ``None`` here and ``UNKNOWN`` in the rendered report, never 0,
and aggregates skip it. Manual-response fields are always UNKNOWN until T10 exists.

Holdout rule (docs/21-strategy-research-runbook.md section 2): daily bars after
2026-09-25 are the untouched research holdout. This module reads daily bars only for
plans the Paper account actually traded (an ENTRY fill exists), only around that
plan's own signal session, and only to reconcile execution against the replay of the
same plan. It never evaluates a strategy and never outputs an aggregate strategy-return
figure: the aggregates are per-plan execution discrepancies and their distribution.

The replay reference is ``strategy.backtest._simulate_trade`` with the plan's own
trigger, maximum entry, initial stop, frozen ATR14 and exit policy (0.10 % modeled
slippage per side). The claim-time ask is not persisted with the claim (only its hash
is), so the reference ask is the maximum valid ask of the 5-minute observation bucket
that contains the claim; ``claim_ask_exact`` is true only when that bucket held one
valid quote. With more quotes the bucket maximum can exceed the claim ask, so the
entry slippage against it is then a lower bound of the true adverse slippage.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, fields, is_dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo

from swing_trading_assistant.paper_performance import (
    PaperPerformanceError,
    PaperPerformanceFill,
    calculate_closed_paper_trade,
)
from swing_trading_assistant.research_attribution import _exit_reason
from swing_trading_assistant.strategy.backtest import _simulate_trade
from swing_trading_assistant.strategy.champion_v1 import DailyBar
from swing_trading_assistant.strategy.exit_policy import EXIT_POLICIES, FIXED_EXIT_POLICY

QueryRunner = Callable[[str, Mapping[str, Any]], list[dict[str, Any]]]

SCHEMA_VERSION = "execution-evidence-v1"
NEW_YORK = ZoneInfo("America/New_York")
UNKNOWN = "UNKNOWN"
HOLDOUT_CUTOFF = date(2026, 9, 25)  # docs/21 section 2: later bars are the research holdout

# --- Frozen P-04 tolerances (docs/reviews/2026-10-strategy-plan-consolidated.md P-04). ---
# They are reported next to the measured values, never turned into PASS/FAIL here; the
# evaluation is a later, registered read.
# Absolute value of the signed mean (replay minus actual) R over matched trades.
TARGET_MEAN_R_DISCREPANCY = Decimal("0.05")
# 95th percentile of per-side adverse slippage, in basis points (positive = adverse).
TARGET_P95_ADVERSE_SLIPPAGE_BP = Decimal("20")
# Prospective sessions with activation evidence before any reading counts.
MINIMUM_SESSIONS = 60
# Matched-observation floor (filled and closed plans with a replay trade). This is a
# placeholder: the binding floor is frozen at registration, before evaluation.
MINIMUM_MATCHED_TRADES = 30

NEVER_TRIGGERED = "NEVER_TRIGGERED"
CANCELLED_BEFORE_SUBMISSION = "CANCELLED_BEFORE_SUBMISSION"
CLAIM_BLOCKED = "CLAIM_BLOCKED"
FILLED_OPEN = "FILLED_OPEN"
FILLED_CLOSED = "FILLED_CLOSED"
EXPIRED = "EXPIRED"
UNRECONCILED = "UNRECONCILED"
# Not a ledger category: a plan still inside its validity window at ``as_of``. The
# ledger excludes it; the W-17 signal-loss rollup counts it as still open.
OPEN_WINDOW = "OPEN_WINDOW"
TERMINAL_CATEGORIES = (
    NEVER_TRIGGERED, CANCELLED_BEFORE_SUBMISSION, CLAIM_BLOCKED, FILLED_OPEN, FILLED_CLOSED,
    EXPIRED,
)
OUTCOMES = ("ELIGIBLE", "WAIT", "CANCEL", "BLOCKED", "ERROR")
STALE_QUOTE_CODE = "STALE_OR_FUTURE_OBSERVATION"
MAXIMUM_ENTRY_CODE = "MAXIMUM_ENTRY_EXCEEDED"
# Reason codes that are never a gate or claim block (WAIT, CANCEL and ERROR codes of
# execution/paper.py check_plan_eligibility and paper_worker_runtime observations).
NON_BLOCK_CODES = frozenset({
    "ENTRY_TRIGGER_NOT_REACHED", "ACTIVATION_WINDOW_NOT_OPEN", "ACTIVATION_OBSERVATION_MISSING",
    STALE_QUOTE_CODE, "OUTSIDE_REGULAR_SESSION", "OUTSIDE_DAILY_ENTRY_WINDOW",
    "INVALID_OR_LOCKED_QUOTE", "INVALID_LAST_TRADE", "SPREAD_TOO_WIDE",
    MAXIMUM_ENTRY_CODE, "SETUP_PRICE_FLOOR_BREACHED", "ACTIVATION_SYMBOL_MISMATCH",
    "PLAN_EXPIRED", "ENTRY_WINDOW_EXPIRED",
    "PLAN_CONTEXT_UNAVAILABLE", "BATCH_ACTIVATION_QUOTE_UNAVAILABLE",
})
# Portfolio-policy codes that mean "no room" rather than a concentration rule.
CAPACITY_CODES = frozenset({
    "PORTFOLIO_SLOT_LIMIT", "PORTFOLIO_ACTIVE_PLAN_LIMIT_EXCEEDED",
    "PORTFOLIO_SETTLED_CASH_LIMIT", "PORTFOLIO_BUYING_POWER_LIMIT",
    "PORTFOLIO_GROSS_NOTIONAL_LIMIT", "PORTFOLIO_PLANNED_RISK_LIMIT",
})
EXIT_PURPOSES = frozenset({
    "ENSURE_PROTECTIVE_STOP", "EXIT_SUBMIT_MARKET_SELL", "EXIT_SUBMIT_STOP_SELL",
    "EXIT_REPLACE_STOP_SELL",
})
REPLAY_LOOKBACK = timedelta(days=30)  # >= 10 prior sessions for dead-money / extension closes
REPLAY_FORWARD = timedelta(days=60)  # entry window plus the longest holding limit
BP = Decimal("10000")

_PLAN_SCOPE = """
  p.portfolio = 'CHAMPION_PAPER'
  AND CAST(timezone('America/New_York', p.published_at) AS date)
      BETWEEN CAST(:start_date AS date) AND CAST(:end_date AS date)
  AND p.published_at <= CAST(:as_of AS timestamptz)
"""

PLANS_SQL = f"""
SELECT CAST(p.id AS text) AS plan_id, i.symbol, v.strategy_id,
       v.version AS strategy_version, s.signal_session,
       coalesce(p.decision_snapshot->'exit_lifecycle'->>'exit_policy', 'fixed-10-v1')
         AS exit_policy,
       p.decision_snapshot->'exit_lifecycle'->>'fixed_atr14' AS atr14,
       p.published_at, p.valid_from, p.expires_at, p.state,
       p.entry_trigger, p.maximum_entry, p.initial_stop, p.quantity,
       p.decision_snapshot->>'portfolio_policy_version' AS portfolio_policy_version,
       EXISTS (SELECT 1 FROM order_intents oi
               WHERE oi.trade_plan_id = p.id AND oi.purpose = 'ENTRY'
                 AND oi.created_at <= CAST(:as_of AS timestamptz)) AS has_entry_intent,
       (SELECT min(e.occurred_at) FROM paper_exit_events e
        WHERE e.trade_plan_id = p.id AND e.phase = 'CLOSED'
          AND e.occurred_at <= CAST(:as_of AS timestamptz)) AS closed_at,
       claim.claimed_at,
       term.action AS terminal_action, term.reason_codes AS terminal_reason_codes,
       term.occurred_at AS terminal_at
FROM trade_plans p
JOIN signals s ON s.id = p.signal_id
JOIN instruments i ON i.id = s.instrument_id
JOIN strategy_versions v ON v.id = s.strategy_version_id
-- One pass over the claim events (W-30). The claim audit row is keyed by the order
-- intent, so no index finds it by plan; a per-plan subquery scanned audit_events once
-- per plan and hit the explain statement timeout on a cold cache.
LEFT JOIN (
  SELECT a.event_data->>'trade_plan_id' AS plan_id, min(a.occurred_at) AS claimed_at
  FROM audit_events a
  WHERE a.action = 'PAPER_ENTRY_PLAN_CLAIMED'
    AND a.occurred_at <= CAST(:as_of AS timestamptz)
  GROUP BY 1
) claim ON claim.plan_id = CAST(p.id AS text)
LEFT JOIN LATERAL (
  SELECT a.action, a.event_data->'reason_codes' AS reason_codes, a.occurred_at
  FROM audit_events a
  WHERE a.entity_type = 'trade_plan' AND a.entity_id = p.id
    AND a.event_data->'reason_codes' IS NOT NULL
    AND a.occurred_at <= CAST(:as_of AS timestamptz)
  ORDER BY a.occurred_at DESC, a.id DESC
  LIMIT 1
) term ON true
WHERE {_PLAN_SCOPE}
ORDER BY p.published_at, p.id
"""

BUCKETS_SQL = f"""
SELECT CAST(b.trade_plan_id AS text) AS plan_id, b.market_session,
       b.bucket_started_at, b.bucket_ended_at, b.valid_quote_count, b.maximum_ask,
       b.outcome_counts, b.reason_counts, b.first_cycle_received_at,
       b.last_cycle_received_at, b.observation_count
FROM paper_plan_execution_observation_buckets b
JOIN trade_plans p ON p.id = b.trade_plan_id
WHERE {_PLAN_SCOPE}
  AND b.created_at <= CAST(:as_of AS timestamptz)
ORDER BY b.trade_plan_id, b.bucket_started_at
"""

# Exit reference price: the stop of a stop order, or the decision bid recorded with
# a market-sell exit command. Anything else stays NULL (UNKNOWN).
FILLS_SQL = f"""
SELECT CAST(oi.trade_plan_id AS text) AS plan_id, oi.purpose,
       f.quantity, f.price, f.executed_at,
       CASE
         WHEN oi.purpose = 'ENSURE_PROTECTIVE_STOP'
           THEN oi.request_snapshot->>'protective_stop_price'
         WHEN oi.purpose IN ('EXIT_SUBMIT_STOP_SELL', 'EXIT_REPLACE_STOP_SELL')
           THEN oi.request_snapshot->'request'->>'stop_price'
         WHEN oi.purpose = 'EXIT_SUBMIT_MARKET_SELL'
           THEN cmd.command_snapshot->'action_evidence'->>'bid'
       END AS exit_reference_price
FROM paper_fill_observations f
JOIN order_intents oi ON oi.id = f.order_intent_id
JOIN trade_plans p ON p.id = oi.trade_plan_id
LEFT JOIN paper_exit_commands cmd
  ON cmd.trade_plan_id = p.id AND cmd.command_id = oi.request_snapshot->>'command_id'
WHERE {_PLAN_SCOPE}
  AND f.broker = 'ALPACA_PAPER'
  AND f.executed_at <= CAST(:as_of AS timestamptz)
  AND f.observed_at <= CAST(:as_of AS timestamptz)
ORDER BY oi.trade_plan_id, f.executed_at, f.id
"""

COMMAND_KINDS_SQL = f"""
SELECT DISTINCT CAST(c.trade_plan_id AS text) AS plan_id, c.kind
FROM paper_exit_commands c
JOIN trade_plans p ON p.id = c.trade_plan_id
WHERE {_PLAN_SCOPE}
  AND c.created_at <= CAST(:as_of AS timestamptz)
"""

# Issued only for plans with an ENTRY fill (holdout rule above).
TRADED_PLAN_BARS_SQL = """
SELECT bar.session_date, bar.open, bar.high, bar.low, bar.close, bar.volume
FROM daily_bars bar
JOIN instruments instrument ON instrument.id = bar.instrument_id
WHERE instrument.symbol = :symbol
  AND bar.quality_status = 'VALID' AND bar.is_complete = true
  AND bar.session_date BETWEEN CAST(:start_date AS date) AND CAST(:end_date AS date)
  AND bar.ingested_at <= CAST(:as_of AS timestamptz)
ORDER BY bar.session_date, bar.ingested_at
"""


@dataclass(frozen=True, slots=True)
class PlanEvidence:
    """One ledger row. ``None`` means UNKNOWN (missing input), never zero."""

    plan_id: str
    symbol: str
    strategy_id: str
    strategy_version: str
    signal_session: date | None
    exit_policy: str
    published_at: datetime | None
    valid_from: datetime | None
    expires_at: datetime | None
    plan_state: str
    entry_trigger: Decimal | None
    maximum_entry: Decimal | None
    initial_stop: Decimal | None
    planned_quantity: Decimal | None
    observation_counts: Mapping[str, int] | None
    stale_quote_skips: int | None
    sessions_observed: tuple[date, ...]
    entry_claim: str  # FILLED | CLAIMED_NOT_FILLED | BLOCKED | NOT_ATTEMPTED
    claim_block_reason_codes: tuple[str, ...]
    claimed_at: datetime | None
    claim_ask: Decimal | None
    claim_ask_exact: bool | None
    entry_fill_at: datetime | None
    entry_fill_price: Decimal | None
    entry_quantity: Decimal | None
    entry_slippage_vs_trigger_bp: Decimal | None
    entry_slippage_vs_claim_ask_bp: Decimal | None
    exit_fill_at: datetime | None
    exit_fill_price: Decimal | None
    exit_quantity: Decimal | None
    exit_reason: str | None
    exit_adverse_slippage_bp: Decimal | None
    realized_r: Decimal | None
    replay_status: str  # TRADED | NO_TRADE | PENDING | INPUT_MISSING | NOT_TRADED_NOT_READ
    replay_entry_session: date | None
    replay_exit_session: date | None
    replay_entry_price: Decimal | None
    replay_exit_price: Decimal | None
    replay_r: Decimal | None
    replay_minus_actual_r: Decimal | None
    replay_minus_actual_entry_bp: Decimal | None
    replay_minus_actual_exit_bp: Decimal | None
    terminal_category: str
    terminal_reason: str | None
    unreconciled_reasons: tuple[str, ...]
    terminal_reason_codes: tuple[str, ...] = ()
    manual_response: str | None = None  # T10 manual evidence: UNKNOWN until it exists
    manual_delay_seconds: Decimal | None = None
    # Entry-latency evidence (W-17) from the 5-minute buckets. An ELIGIBLE outcome is
    # only possible on a quote that passed the 5-second freshness check, so these
    # mean "eligible on fresh quotes". ``first_eligible_at`` is the first receipt of
    # the first bucket holding an ELIGIBLE check (a lower bound; exact when every
    # check of that bucket was ELIGIBLE); ``last_eligible_at`` is the last receipt of
    # the last such bucket (an upper bound). None when the plan was never ELIGIBLE
    # or has no observations (``observation_counts`` tells the two apart).
    first_eligible_at: datetime | None = None
    first_eligible_exact: bool | None = None
    last_eligible_at: datetime | None = None
    # Stale-quote checks inside buckets that also held an ELIGIBLE check.
    stale_quote_skips_while_eligible: int | None = None
    # W-24: the sizing/capacity policy recorded on the plan (quantity scale only;
    # R and bp discrepancies are size-invariant). None: not read.
    portfolio_policy_version: str | None = None


@dataclass(frozen=True, slots=True)
class Distribution:
    count: int
    unknown: int
    mean: Decimal | None
    median: Decimal | None
    p95: Decimal | None
    maximum: Decimal | None


@dataclass(frozen=True, slots=True)
class ExecutionEvidence:
    start_date: date
    end_date: date
    as_of: datetime
    plans: tuple[PlanEvidence, ...]
    open_window_excluded: tuple[str, ...]
    category_counts: Mapping[str, int]
    reconciled_percent: Decimal | None
    reconciliation_passed: bool
    matched_trades: int
    sessions_covered: int
    replay_minus_actual_r: Distribution
    replay_minus_actual_entry_bp: Distribution
    replay_minus_actual_exit_bp: Distribution
    entry_adverse_slippage_bp: Distribution
    entry_slippage_vs_trigger_bp: Distribution
    exit_adverse_slippage_bp: Distribution
    missed_opportunities: Mapping[str, int]
    evidence_status: str  # INCOMPLETE | MEASURED (never PASS/FAIL)
    incomplete_reasons: tuple[str, ...]
    bar_symbols_read: tuple[str, ...] = field(default_factory=tuple)


# --- value parsing (SQLAlchemy rows and psql JSON rows) ---


def _dec(value: object) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() else None


def _dt(value: object) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
    return parsed if parsed.tzinfo is not None else None


def _date(value: object) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.astimezone(NEW_YORK).date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _codes(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        return (value,)
    if isinstance(value, Iterable):
        return tuple(str(item) for item in value)
    return ()


def _counts(value: object) -> dict[str, int]:
    if not isinstance(value, Mapping):
        return {}
    result: dict[str, int] = {}
    for key, raw in value.items():
        number = _dec(raw)
        if number is not None:
            result[str(key)] = int(number)
    return result


def _bp(numerator: Decimal, denominator: Decimal) -> Decimal:
    return numerator / denominator * BP


# --- per-plan evidence ---


@dataclass(slots=True)
class _Fills:
    entry: list[PaperPerformanceFill] = field(default_factory=list)
    exit: list[PaperPerformanceFill] = field(default_factory=list)
    exit_references: list[Decimal | None] = field(default_factory=list)


def _vwap(fills: Sequence[PaperPerformanceFill]) -> tuple[Decimal, Decimal] | None:
    quantity = sum((fill.quantity for fill in fills), Decimal(0))
    if not fills or quantity <= 0:
        return None
    return sum((f.quantity * f.price for f in fills), Decimal(0)) / quantity, quantity


def _classify(
    *, state: str, has_entry_fill: bool, has_entry_intent: bool, closed: bool,
    counts: Mapping[str, int] | None, block_codes: tuple[str, ...],
    terminal_action: str | None, performance_error: str | None,
) -> tuple[str, str | None, tuple[str, ...]]:
    """Return (category, terminal reason, unreconciled reasons); exactly one category."""
    if has_entry_fill:
        if closed and state == "CLOSED":
            if performance_error is not None:
                return UNRECONCILED, None, (performance_error,)
            return FILLED_CLOSED, None, ()
        if not closed and state == "ACTIVE":
            return FILLED_OPEN, None, ()
        return UNRECONCILED, None, (f"FILL_STATE_MISMATCH_{state}",)
    if has_entry_intent:
        if state in {"EXPIRED", "CLOSED"}:
            return EXPIRED, "ENTRY_ORDER_ENDED_UNFILLED", ()
        return UNRECONCILED, None, (f"UNFILLED_ENTRY_INTENT_STATE_{state}",)
    if state == "CANCELED":
        if terminal_action is None:
            return UNRECONCILED, None, ("CANCEL_EVIDENCE_MISSING",)
        return CANCELLED_BEFORE_SUBMISSION, terminal_action, ()
    if state == "EXPIRED":
        if terminal_action is None:
            return UNRECONCILED, None, ("EXPIRY_EVIDENCE_MISSING",)
        if counts is None:
            return UNRECONCILED, None, ("NO_ACTIVATION_OBSERVATIONS",)
        if block_codes:
            return CLAIM_BLOCKED, terminal_action, ()
        if counts.get("ELIGIBLE", 0) > 0:
            return EXPIRED, "ELIGIBLE_NOT_CLAIMED", ()
        return NEVER_TRIGGERED, terminal_action, ()
    if state == "PUBLISHED_NO_SUBMISSION":
        return UNRECONCILED, None, ("EXPIRY_NOT_RECORDED",)
    return UNRECONCILED, None, (f"UNEXPECTED_PLAN_STATE_{state}",)


def _replay(
    run: QueryRunner, plan: Mapping[str, Any], *, as_of: datetime, read: list[str],
) -> tuple[str, Any]:
    signal_session = _date(plan["signal_session"])
    trigger, maximum = _dec(plan["entry_trigger"]), _dec(plan["maximum_entry"])
    stop, atr = _dec(plan["initial_stop"]), _dec(plan["atr14"])
    policy = str(plan["exit_policy"] or FIXED_EXIT_POLICY)
    if (
        signal_session is None or trigger is None or maximum is None or stop is None
        or atr is None or atr <= 0 or policy not in EXIT_POLICIES
    ):
        return "INPUT_MISSING", None
    end = min(as_of.astimezone(NEW_YORK).date(), signal_session + REPLAY_FORWARD)
    symbol = str(plan["symbol"])
    read.append(symbol)
    rows = run(TRADED_PLAN_BARS_SQL, {
        "symbol": symbol, "start_date": signal_session - REPLAY_LOOKBACK,
        "end_date": end, "as_of": as_of,
    })
    series: list[DailyBar] = []
    for row in rows:
        session = _date(row["session_date"])
        open_, high, low = _dec(row["open"]), _dec(row["high"]), _dec(row["low"])
        close, volume = _dec(row["close"]), _dec(row["volume"])
        if (session is None or open_ is None or high is None or low is None or close is None
                or volume is None):
            return "INPUT_MISSING", None
        bar = DailyBar(session, open_, high, low, close, volume)
        if series and series[-1].session == session:
            series[-1] = bar  # latest ingested revision wins
        else:
            series.append(bar)
    index = next((i for i, bar in enumerate(series) if bar.session == signal_session), None)
    if index is None:
        return "INPUT_MISSING", None
    try:
        trade = _simulate_trade(
            symbol=symbol, bars=tuple(series), signal_index=index, regime=UNKNOWN,
            entry_trigger=trigger, maximum_entry=maximum, initial_stop=stop, atr14=atr,
            exit_policy=policy,
        )
    except (IndexError, ValueError):
        return "PENDING", None  # the policy horizon is not complete in the available bars
    if trade is None:
        return "NO_TRADE", None
    return "TRADED", trade


def _eligible_span(
    buckets: Sequence[Mapping[str, Any]],
) -> tuple[datetime | None, bool | None, datetime | None, int]:
    """First/last ELIGIBLE receipt bounds and the stale checks inside ELIGIBLE buckets."""
    eligible: list[tuple[datetime, datetime, bool, int]] = []
    for bucket in buckets:
        outcome = _counts(bucket["outcome_counts"])
        if outcome.get("ELIGIBLE", 0) <= 0:
            continue
        started = _dt(bucket.get("first_cycle_received_at")) or _dt(bucket["bucket_started_at"])
        ended = _dt(bucket.get("last_cycle_received_at")) or _dt(bucket["bucket_ended_at"])
        if started is None or ended is None:
            continue
        total = _dec(bucket.get("observation_count"))
        observed = int(total) if total is not None else sum(outcome.values())
        stale = _counts(bucket["reason_counts"]).get(STALE_QUOTE_CODE, 0)
        eligible.append((started, ended, outcome["ELIGIBLE"] == observed, stale))
    if not eligible:
        return None, None, None, 0
    eligible.sort(key=lambda item: item[0])
    return (eligible[0][0], eligible[0][2], max(item[1] for item in eligible),
            sum(item[3] for item in eligible))


def _plan_row(
    run: QueryRunner, plan: Mapping[str, Any], buckets: Sequence[Mapping[str, Any]],
    fills: _Fills, kinds: set[str], *, as_of: datetime, read: list[str],
    replay: bool = True, open_window: bool = False,
) -> PlanEvidence:
    counts: dict[str, int] | None = None
    reasons: Counter[str] = Counter()
    block_codes: set[str] = set()
    sessions: set[date] = set()
    for bucket in buckets:
        outcome = _counts(bucket["outcome_counts"])
        bucket_reasons = _counts(bucket["reason_counts"])
        counts = counts or dict.fromkeys(OUTCOMES, 0)
        for key, value in outcome.items():
            counts[key] = counts.get(key, 0) + value
        reasons.update(bucket_reasons)
        if outcome.get("BLOCKED", 0) > 0:
            block_codes.update(code for code in bucket_reasons if code not in NON_BLOCK_CODES)
        session = _date(bucket["market_session"])
        if session is not None:
            sessions.add(session)
    stale = None if counts is None else reasons.get(STALE_QUOTE_CODE, 0)
    first_eligible, first_exact, last_eligible, stale_eligible = _eligible_span(buckets)

    claimed_at = _dt(plan["claimed_at"])
    claim_ask = claim_exact = None
    if claimed_at is not None:
        for bucket in buckets:
            started, ended = _dt(bucket["bucket_started_at"]), _dt(bucket["bucket_ended_at"])
            if started is not None and ended is not None and started <= claimed_at < ended:
                claim_ask = _dec(bucket["maximum_ask"])
                quotes = _dec(bucket["valid_quote_count"])
                claim_exact = None if claim_ask is None or quotes is None else quotes == 1

    trigger = _dec(plan["entry_trigger"])
    stop = _dec(plan["initial_stop"])
    entry = _vwap(fills.entry)
    exit_ = _vwap(fills.exit)
    entry_price, entry_qty = entry if entry else (None, None)
    exit_price, exit_qty = exit_ if exit_ else (None, None)
    has_fill = entry is not None
    has_intent = plan["has_entry_intent"] is True or str(plan["has_entry_intent"]) == "true"
    closed = plan["closed_at"] is not None

    realized_r = None
    performance_error = None
    if has_fill and closed:
        try:
            if stop is None:
                raise PaperPerformanceError("PAPER_PERFORMANCE_INVALID_INITIAL_STOP", "stop")
            result = calculate_closed_paper_trade(
                entry_fills=tuple(fills.entry), exit_fills=tuple(fills.exit), initial_stop=stop,
            )
            realized_r = result.realized_r_multiple
        except PaperPerformanceError as error:
            performance_error = error.code

    exit_slippage = None
    if fills.exit and all(ref is not None and ref > 0 for ref in fills.exit_references):
        weighted = sum(
            (f.quantity * _bp(ref - f.price, ref)
             for f, ref in zip(fills.exit, fills.exit_references, strict=True)
             if ref is not None),
            Decimal(0),
        )
        exit_slippage = weighted / sum((f.quantity for f in fills.exit), Decimal(0))

    if has_fill and replay:
        replay_status, trade = _replay(run, plan, as_of=as_of, read=read)
    elif has_fill:
        replay_status, trade = "NOT_READ", None  # classification-only caller (W-17)
    else:
        replay_status, trade = "NOT_TRADED_NOT_READ", None
    replay_entry = replay_exit = replay_r = None
    if trade is not None:
        replay_entry = trade.entry_price
        replay_exit = trade.entry_price + trade.realized_pnl  # quantity-weighted, per share
        replay_r = trade.realized_r

    terminal_codes = _codes(plan["terminal_reason_codes"])
    category, terminal_reason, unreconciled = _classify(
        state=str(plan["state"]), has_entry_fill=has_fill, has_entry_intent=has_intent,
        closed=closed, counts=counts, block_codes=tuple(sorted(block_codes)),
        terminal_action=plan["terminal_action"], performance_error=performance_error,
    )
    if open_window:
        category, terminal_reason, unreconciled = OPEN_WINDOW, None, ()
    if category == CANCELLED_BEFORE_SUBMISSION and terminal_codes:
        terminal_reason = ",".join(terminal_codes)
    entry_claim = (
        "FILLED" if has_fill else "CLAIMED_NOT_FILLED" if has_intent
        else "BLOCKED" if block_codes else "NOT_ATTEMPTED"
    )
    return PlanEvidence(
        plan_id=str(plan["plan_id"]),
        symbol=str(plan["symbol"]),
        strategy_id=str(plan["strategy_id"]),
        strategy_version=str(plan["strategy_version"]),
        signal_session=_date(plan["signal_session"]),
        exit_policy=str(plan["exit_policy"] or FIXED_EXIT_POLICY),
        published_at=_dt(plan["published_at"]),
        valid_from=_dt(plan["valid_from"]),
        expires_at=_dt(plan["expires_at"]),
        plan_state=str(plan["state"]),
        entry_trigger=trigger,
        maximum_entry=_dec(plan["maximum_entry"]),
        initial_stop=stop,
        planned_quantity=_dec(plan["quantity"]),
        observation_counts=counts,
        stale_quote_skips=stale,
        sessions_observed=tuple(sorted(sessions)),
        entry_claim=entry_claim,
        claim_block_reason_codes=tuple(sorted(block_codes)),
        claimed_at=claimed_at,
        claim_ask=claim_ask,
        claim_ask_exact=claim_exact,
        entry_fill_at=min((f.executed_at for f in fills.entry), default=None),
        entry_fill_price=entry_price,
        entry_quantity=entry_qty,
        entry_slippage_vs_trigger_bp=(
            None if entry_price is None or trigger is None or trigger <= 0
            else _bp(entry_price - trigger, trigger)
        ),
        entry_slippage_vs_claim_ask_bp=(
            None if entry_price is None or claim_ask is None or claim_ask <= 0
            else _bp(entry_price - claim_ask, claim_ask)
        ),
        exit_fill_at=max((f.executed_at for f in fills.exit), default=None),
        exit_fill_price=exit_price,
        exit_quantity=exit_qty,
        exit_reason=None if realized_r is None else _exit_reason(kinds, realized_r),
        exit_adverse_slippage_bp=exit_slippage,
        realized_r=realized_r,
        replay_status=replay_status,
        replay_entry_session=None if trade is None else trade.entry_session,
        replay_exit_session=None if trade is None else trade.exit_session,
        replay_entry_price=replay_entry,
        replay_exit_price=replay_exit,
        replay_r=replay_r,
        replay_minus_actual_r=(
            None if replay_r is None or realized_r is None else replay_r - realized_r
        ),
        replay_minus_actual_entry_bp=(
            None if replay_entry is None or entry_price is None
            else _bp(replay_entry - entry_price, replay_entry)
        ),
        replay_minus_actual_exit_bp=(
            None if replay_exit is None or exit_price is None or realized_r is None
            or replay_exit <= 0 else _bp(replay_exit - exit_price, replay_exit)
        ),
        terminal_category=category,
        terminal_reason=terminal_reason,
        unreconciled_reasons=unreconciled,
        terminal_reason_codes=terminal_codes,
        first_eligible_at=first_eligible,
        first_eligible_exact=first_exact,
        last_eligible_at=last_eligible,
        stale_quote_skips_while_eligible=None if counts is None else stale_eligible,
        portfolio_policy_version=(
            None if plan.get("portfolio_policy_version") is None
            else str(plan["portfolio_policy_version"])
        ),
    )


# --- aggregates ---


def percentile(values: Sequence[Decimal], fraction: Decimal) -> Decimal | None:
    """Nearest-rank percentile: the ceil(fraction * n)-th smallest value."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(fraction * len(ordered)))
    return ordered[rank - 1]


def distribution(values: Sequence[Decimal | None]) -> Distribution:
    known = [value for value in values if value is not None]
    unknown = len(values) - len(known)
    if not known:
        return Distribution(0, unknown, None, None, None, None)
    ordered = sorted(known)
    middle = len(ordered) // 2
    median = (
        ordered[middle] if len(ordered) % 2
        else (ordered[middle - 1] + ordered[middle]) / 2
    )
    return Distribution(
        len(known), unknown, sum(known, Decimal(0)) / len(known), median,
        percentile(known, Decimal("0.95")), ordered[-1],
    )


def _missed_cause(row: PlanEvidence) -> str:
    """Exclusive primary cause, first match wins."""
    if CAPACITY_CODES.intersection(row.claim_block_reason_codes):
        return "capacity"
    if row.claim_block_reason_codes:
        return "claim_blocked"
    if MAXIMUM_ENTRY_CODE in row.terminal_reason_codes:
        return "maximum_entry_exceeded"
    if row.stale_quote_skips:
        return "stale_quote"
    return "other"


def build_evidence(
    plans: Sequence[PlanEvidence], *, start_date: date, end_date: date, as_of: datetime,
    open_window_excluded: Sequence[str] = (), bar_symbols_read: Sequence[str] = (),
) -> ExecutionEvidence:
    categories = Counter(row.terminal_category for row in plans)
    classified = sum(categories[name] for name in TERMINAL_CATEGORIES)
    percent = None if not plans else Decimal(classified) * 100 / len(plans)
    passed = bool(plans) and classified == len(plans)
    filled = [row for row in plans if row.terminal_category in {FILLED_OPEN, FILLED_CLOSED}]
    matched = [
        row for row in filled
        if row.terminal_category == FILLED_CLOSED and row.replay_minus_actual_r is not None
    ]
    missed = Counter({"capacity": 0, "claim_blocked": 0, "maximum_entry_exceeded": 0,
                      "stale_quote": 0, "other": 0})
    for row in plans:
        if (row.terminal_category not in {FILLED_OPEN, FILLED_CLOSED, UNRECONCILED}
                and row.observation_counts is not None
                and row.observation_counts.get("ELIGIBLE", 0) > 0):
            missed[_missed_cause(row)] += 1
    sessions = {session for row in plans for session in row.sessions_observed}
    reasons: list[str] = []
    if not plans:
        reasons.append("NO_PLANS_IN_RANGE")
    elif not passed:
        reasons.append("RECONCILIATION_BELOW_100_PERCENT")
    if len(sessions) < MINIMUM_SESSIONS:
        reasons.append("SESSIONS_BELOW_MINIMUM")
    if len(matched) < MINIMUM_MATCHED_TRADES:
        reasons.append("MATCHED_TRADES_BELOW_MINIMUM")
    return ExecutionEvidence(
        start_date=start_date,
        end_date=end_date,
        as_of=as_of,
        plans=tuple(plans),
        open_window_excluded=tuple(open_window_excluded),
        category_counts={name: categories[name] for name in (*TERMINAL_CATEGORIES, UNRECONCILED)},
        reconciled_percent=percent,
        reconciliation_passed=passed,
        matched_trades=len(matched),
        sessions_covered=len(sessions),
        replay_minus_actual_r=distribution([row.replay_minus_actual_r for row in matched]),
        replay_minus_actual_entry_bp=distribution(
            [row.replay_minus_actual_entry_bp for row in matched]),
        replay_minus_actual_exit_bp=distribution(
            [row.replay_minus_actual_exit_bp for row in matched]),
        entry_adverse_slippage_bp=distribution(
            [row.entry_slippage_vs_claim_ask_bp for row in filled]),
        entry_slippage_vs_trigger_bp=distribution(
            [row.entry_slippage_vs_trigger_bp for row in filled]),
        exit_adverse_slippage_bp=distribution(
            [row.exit_adverse_slippage_bp for row in filled if row.exit_fill_price is not None]),
        missed_opportunities=dict(missed),
        evidence_status="INCOMPLETE" if reasons else "MEASURED",
        incomplete_reasons=tuple(reasons),
        bar_symbols_read=tuple(sorted(set(bar_symbols_read))),
    )


@dataclass(frozen=True, slots=True)
class CollectedPlans:
    """Per-plan rows before aggregation: the ledger rows and the still-open plans."""

    rows: tuple[PlanEvidence, ...]  # terminal at as_of: exactly the ledger rows
    open_rows: tuple[PlanEvidence, ...]  # validity window still open (OPEN_WINDOW)
    bar_symbols_read: tuple[str, ...]


def collect_execution_evidence(
    run: QueryRunner, *, start_date: date, end_date: date, as_of: datetime,
) -> ExecutionEvidence:
    """Read-only collection; every query is a SELECT bound to the same plan scope."""
    collected = collect_plan_rows(run, start_date=start_date, end_date=end_date, as_of=as_of)
    return build_evidence(
        collected.rows, start_date=start_date, end_date=end_date, as_of=as_of.astimezone(UTC),
        open_window_excluded=[row.plan_id for row in collected.open_rows],
        bar_symbols_read=collected.bar_symbols_read,
    )


def collect_plan_rows(
    run: QueryRunner, *, start_date: date, end_date: date, as_of: datetime,
    replay: bool = True,
) -> CollectedPlans:
    """The one W-15 per-plan classification, shared by the ledger and the W-17 rollup.

    ``replay=False`` skips the daily-bar replay, so no bar is read at all; the
    terminal category never depends on the replay.
    """
    if as_of.tzinfo is None or as_of.utcoffset() is None:
        raise ValueError("as_of must be timezone-aware")
    if end_date < start_date:
        raise ValueError("end_date precedes start_date")
    as_of = as_of.astimezone(UTC)
    scope = {"start_date": start_date, "end_date": end_date, "as_of": as_of}
    plans = run(PLANS_SQL, scope)
    buckets: dict[str, list[dict[str, Any]]] = {}
    for row in run(BUCKETS_SQL, scope):
        buckets.setdefault(str(row["plan_id"]), []).append(row)
    fills: dict[str, _Fills] = {}
    for row in run(FILLS_SQL, scope):
        quantity, price = _dec(row["quantity"]), _dec(row["price"])
        executed_at = _dt(row["executed_at"])
        if quantity is None or price is None or executed_at is None:
            continue  # incoherent fill rows surface through PaperPerformanceError instead
        fill = PaperPerformanceFill(quantity, price, executed_at)
        target = fills.setdefault(str(row["plan_id"]), _Fills())
        if row["purpose"] == "ENTRY":
            target.entry.append(fill)
        elif row["purpose"] in EXIT_PURPOSES:
            target.exit.append(fill)
            target.exit_references.append(_dec(row["exit_reference_price"]))
    kinds: dict[str, set[str]] = {}
    for row in run(COMMAND_KINDS_SQL, scope):
        kinds.setdefault(str(row["plan_id"]), set()).add(str(row["kind"]))
    rows: list[PlanEvidence] = []
    open_rows: list[PlanEvidence] = []
    read: list[str] = []
    for plan in plans:
        plan_id = str(plan["plan_id"])
        plan_fills = fills.get(plan_id, _Fills())
        expires_at = _dt(plan["expires_at"])
        open_window = (  # window still open: not terminal yet
            not plan_fills.entry
            and str(plan["state"]) in {"PUBLISHED_NO_SUBMISSION", "ACTIVE"}
            and expires_at is not None and expires_at > as_of
        )
        (open_rows if open_window else rows).append(_plan_row(
            run, plan, buckets.get(plan_id, []), plan_fills, kinds.get(plan_id, set()),
            as_of=as_of, read=read, replay=replay, open_window=open_window,
        ))
    return CollectedPlans(tuple(rows), tuple(open_rows), tuple(read))


# --- rendering ---

_QUANTA = {"bp": Decimal("0.01"), "r": Decimal("0.0001"), "price": Decimal("0.0001"),
           "percent": Decimal("0.01")}


def _q(value: Decimal | None, kind: str) -> Decimal | None:
    return None if value is None else value.quantize(_QUANTA[kind], rounding=ROUND_HALF_UP)


def _kind(name: str) -> str | None:
    if name.endswith("_bp"):
        return "bp"
    if name.endswith("_r") or name == "realized_r":
        return "r"
    if name.endswith(("_price", "_ask", "_trigger", "_entry", "_stop")):
        return "price"
    return None


def jsonable(value: Any, name: str = "", kind: str | None = None) -> Any:
    """None -> "UNKNOWN"; Decimals quantized by field kind and rendered as strings."""
    if value is None:
        return UNKNOWN
    if isinstance(value, bool | int | str):
        return value
    if isinstance(value, Decimal):
        quantum = kind or _kind(name)
        return str(value if quantum is None else _q(value, quantum))
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if is_dataclass(value) and not isinstance(value, type):
        return {item.name: jsonable(getattr(value, item.name), item.name, kind)
                for item in fields(value)}
    if isinstance(value, Mapping):
        return {str(key): jsonable(item, str(key), kind) for key, item in value.items()}
    if isinstance(value, list | tuple | set | frozenset):
        return [jsonable(item, name, kind) for item in value]
    return str(value)


def render_json(evidence: ExecutionEvidence) -> dict[str, Any]:
    """Per-plan execution discrepancies and their distribution; no strategy return."""
    return {
        "schema_version": SCHEMA_VERSION,
        "scope": "paper_execution_reconciliation_not_strategy_evaluation",
        "range": {"start_date": evidence.start_date.isoformat(),
                  "end_date": evidence.end_date.isoformat(),
                  "as_of": evidence.as_of.astimezone(UTC).isoformat()},
        "tolerances": {
            "status": "FROZEN_REPORTED_NOT_PASS_FAIL",
            "target_abs_mean_r_discrepancy": str(TARGET_MEAN_R_DISCREPANCY),
            "target_p95_adverse_slippage_bp": str(TARGET_P95_ADVERSE_SLIPPAGE_BP),
            "minimum_sessions": MINIMUM_SESSIONS,
            "minimum_matched_trades": MINIMUM_MATCHED_TRADES,
            "matched_floor_note": "placeholder; the binding floor is frozen at registration",
        },
        "reconciliation": {
            "plans": len(evidence.plans),
            "category_counts": dict(evidence.category_counts),
            "reconciled_percent": jsonable(evidence.reconciled_percent, kind="percent"),
            "passed": evidence.reconciliation_passed,
            "unreconciled": [
                {"plan_id": row.plan_id, "symbol": row.symbol,
                 "reasons": list(row.unreconciled_reasons)}
                for row in evidence.plans if row.terminal_category == UNRECONCILED
            ],
            "open_window_excluded": list(evidence.open_window_excluded),
        },
        "aggregates": {
            "matched_trades": evidence.matched_trades,
            "sessions_covered": evidence.sessions_covered,
            "replay_minus_actual_r": jsonable(evidence.replay_minus_actual_r, kind="r"),
            "replay_minus_actual_entry_bp": jsonable(
                evidence.replay_minus_actual_entry_bp, kind="bp"),
            "replay_minus_actual_exit_bp": jsonable(
                evidence.replay_minus_actual_exit_bp, kind="bp"),
            "entry_adverse_slippage_vs_claim_ask_bp": jsonable(
                evidence.entry_adverse_slippage_bp, kind="bp"),
            "entry_slippage_vs_trigger_bp": jsonable(
                evidence.entry_slippage_vs_trigger_bp, kind="bp"),
            "exit_adverse_slippage_vs_order_reference_bp": jsonable(
                evidence.exit_adverse_slippage_bp, kind="bp"),
            "missed_opportunities": dict(evidence.missed_opportunities),
        },
        "evidence_status": evidence.evidence_status,
        "incomplete_reasons": list(evidence.incomplete_reasons),
        "manual_evidence": {"manual_response": UNKNOWN, "manual_delay_seconds": UNKNOWN,
                            "source": "T10 real-account evidence not connected"},
        "bar_symbols_read": list(evidence.bar_symbols_read),
        "plans": [jsonable(row) for row in evidence.plans],
    }


def render_text(evidence: ExecutionEvidence) -> str:
    def fmt(value: Decimal | None, kind: str, suffix: str = "") -> str:
        return UNKNOWN if value is None else f"{_q(value, kind)}{suffix}"

    counts = evidence.category_counts
    missed = evidence.missed_opportunities
    r = evidence.replay_minus_actual_r
    entry = evidence.entry_adverse_slippage_bp
    exit_ = evidence.exit_adverse_slippage_bp
    lines = [
        f"Execution evidence {evidence.start_date} to {evidence.end_date} "
        f"(as of {evidence.as_of.astimezone(UTC).isoformat()}): {evidence.evidence_status}"
        + (f" [{', '.join(evidence.incomplete_reasons)}]" if evidence.incomplete_reasons else ""),
        f"Plans {len(evidence.plans)}, reconciled "
        f"{fmt(evidence.reconciled_percent, 'percent', ' %')} "
        f"({'PASS' if evidence.reconciliation_passed else 'NOT RECONCILED'}); "
        + ", ".join(f"{name.lower()} {counts[name]}" for name in counts)
        + f"; open window excluded {len(evidence.open_window_excluded)}",
        f"Sessions covered {evidence.sessions_covered}/{MINIMUM_SESSIONS}, matched trades "
        f"{evidence.matched_trades}/{MINIMUM_MATCHED_TRADES} (floor frozen at registration)",
        f"Replay minus actual R: mean {fmt(r.mean, 'r')}, median {fmt(r.median, 'r')} "
        f"(target |mean| <= {TARGET_MEAN_R_DISCREPANCY} R)",
        f"Adverse slippage p95: entry {fmt(entry.p95, 'bp', ' bp')} (n={entry.count}, "
        f"unknown {entry.unknown}), exit {fmt(exit_.p95, 'bp', ' bp')} (n={exit_.count}, "
        f"unknown {exit_.unknown}) (target <= {TARGET_P95_ADVERSE_SLIPPAGE_BP} bp)",
        "Missed opportunities: " + ", ".join(f"{k} {v}" for k, v in missed.items()),
        "Manual response and delay: UNKNOWN (T10 not connected)",
    ]
    return "\n".join(lines) + "\n"
