"""Signal-led conditional research, independent of Paper account execution state."""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, time
from decimal import Decimal, InvalidOperation
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from swing_trading_assistant.config import Settings
from swing_trading_assistant.database import build_session_factory
from swing_trading_assistant.paper_universe import universe_policy_for_version
from swing_trading_assistant.paper_universe_coverage import (
    operational_release_usable,
    research_release_complete,
)
from swing_trading_assistant.persistence.champion import _hash_json
from swing_trading_assistant.strategy.shadow_planning_replay import FrozenDailyBarsSource
from swing_trading_assistant.strategy.shadow_qualification import ShadowEvidenceError

NEW_YORK = ZoneInfo("America/New_York")
EntryStatus = Literal[
    "UPCOMING", "WINDOW_OPEN_PRICE_UNCHECKED", "BETWEEN_SESSIONS", "EXPIRED", "UNVERIFIED"
]


class OpportunityError(ValueError):
    """The stored signal evidence cannot support conditional research guidance."""


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class EntryWindow(_Model):
    opens_at: AwareDatetime
    closes_at: AwareDatetime


class Opportunity(_Model):
    rank: int = Field(ge=1, le=100)
    symbol: str = Field(pattern=r"^[A-Z][A-Z0-9.-]{0,14}$")
    action: Literal["RESEARCH"] = "RESEARCH"
    evaluation_id: uuid.UUID
    source_decision_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_input_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    signal_session: date
    strategy_id: str
    strategy_version: str
    parameter_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    signal_status: Literal["ACCEPTED", "CAPACITY_SKIPPED"]
    rationale: str = Field(max_length=500)
    entry_trigger: str
    maximum_entry: str
    initial_stop: str
    pullback_low: str
    fixed_signal_atr14: str
    exit_policy: Literal["trend-pullback-v1-conditional-exits", "conditional-hold-v1"] = (
        "trend-pullback-v1-conditional-exits"
    )
    exit_guidance: str = Field(max_length=1000)
    valid_from: AwareDatetime | None
    expires_at: AwareDatetime | None
    entry_windows: tuple[EntryWindow, ...] = Field(max_length=2)
    entry_status: EntryStatus
    latest_price_verified: Literal[False] = False
    research_only: Literal[True] = True
    real_account_action: Literal["NOT_ASSESSED"] = "NOT_ASSESSED"
    execution_authority: Literal[False] = False


class OpportunitySnapshot(_Model):
    schema_version: Literal["signal-opportunities-v1"] = "signal-opportunities-v1"
    generated_at: AwareDatetime
    status: Literal["AVAILABLE", "UNVERIFIED"]
    reasons: tuple[str, ...] = Field(max_length=8)
    signal_session: date | None = None
    universe_release_id: uuid.UUID | None = None
    universe_release_hash: str | None = None
    strategy_id: str | None = None
    strategy_version: str | None = None
    parameter_hash: str | None = None
    evaluated_symbols: int = Field(ge=0, le=100)
    ranking_rule: Literal["STRATEGY_PRIORITY;SYMBOL"] = "STRATEGY_PRIORITY;SYMBOL"
    latest_price_verified: Literal[False] = False
    research_only: Literal[True] = True
    real_account_action: Literal["NOT_ASSESSED"] = "NOT_ASSESSED"
    execution_authority: Literal[False] = False
    items: tuple[Opportunity, ...] = Field(max_length=100)

    def as_json_value(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


def _decimal(value: object) -> Decimal:
    result = Decimal(str(value))
    if not result.is_finite():
        raise OpportunityError("Non-finite signal value.")
    return result


def entry_windows(sessions: Sequence[Mapping[str, Any]]) -> tuple[EntryWindow, ...]:
    """Use canonical sessions, never weekdays or a continuous overnight window."""
    if len(sessions) != 2:
        return ()
    result: list[EntryWindow] = []
    for row in sessions:
        opens = max(row["open_at"], datetime.combine(
            row["session_date"], time(9, 45), NEW_YORK
        ).astimezone(UTC))
        closes = min(row["close_at"], datetime.combine(
            row["session_date"], time(15, 45), NEW_YORK
        ).astimezone(UTC))
        if opens >= closes or (result and opens <= result[-1].closes_at):
            return ()
        result.append(EntryWindow(opens_at=opens, closes_at=closes))
    return tuple(result)


def entry_status(windows: tuple[EntryWindow, ...], now: datetime) -> EntryStatus:
    if len(windows) != 2:
        return "UNVERIFIED"
    if now < windows[0].opens_at:
        return "UPCOMING"
    if now >= windows[-1].closes_at:
        return "EXPIRED"
    if any(window.opens_at <= now < window.closes_at for window in windows):
        return "WINDOW_OPEN_PRICE_UNCHECKED"
    return "BETWEEN_SESSIONS"


def _members(release: Mapping[str, Any]) -> tuple[str, ...]:
    snapshot = release["selection_snapshot"]
    core = snapshot["core_symbols"]
    dynamic = [item["symbol"] for item in snapshot["dynamic_members"]]
    members = (*core, *dynamic)
    try:
        target_size = universe_policy_for_version(release["policy_version"]).target_size
    except ValueError as error:
        raise OpportunityError("Universe release policy is unknown.") from error
    if (
        not operational_release_usable(release)
        or release["paper_authority"] is not True or release["live_authority"] is not False
        or snapshot.get("paper_authority") is not True
        or snapshot.get("live_authority") is not False
        or snapshot.get("schema_version") != "1.0"
        or release["decision_hash"] != _hash_json(snapshot)
        or snapshot["signal_session"] != release["signal_session"].isoformat()
        or snapshot["policy_version"] != release["policy_version"]
        or snapshot["base_universe_version"] != release["base_universe_version"]
        or release["core_count"] != len(core) or release["dynamic_count"] != len(dynamic)
        or snapshot["target_size"] != target_size or release["target_size"] != target_size
        or not 1 <= len(core) <= len(members) <= target_size
        or len(set(members)) != len(members)
    ):
        raise OpportunityError("Universe release is incomplete or inconsistent.")
    return tuple(sorted(members))


def _validate_evaluations(
    release: Mapping[str, Any], authority: Mapping[str, Any], rows: Sequence[Mapping[str, Any]],
    now: datetime,
) -> None:
    if tuple(row["symbol"] for row in rows) != _members(release):
        raise OpportunityError("Latest active-strategy population is incomplete.")
    dynamic = {item["symbol"] for item in release["selection_snapshot"]["dynamic_members"]}
    version = f"{release['policy_version']}:{release['decision_hash'][:12]}"
    for row in rows:
        snapshot = row["decision_snapshot"]
        hashes = snapshot["bar_content_hashes"]
        universe = snapshot["features"]["universe"]
        if (
            row["created_at"] > now or snapshot["status"] != row["status"]
            or row["decision_hash"] != _hash_json(snapshot)
            or any(snapshot[key] != authority[key] for key in (
                "strategy_id", "parameter_hash", "code_hash"
            ))
            or snapshot["strategy_version"] != authority["version"]
            or universe["version"] != version
            or (row["symbol"] in dynamic) != (universe["bucket"] == "dynamic_candidate")
            or not isinstance(hashes, list)
            or row["input_hash"] != _hash_json({
                "bar_content_hashes": hashes, "effective_regime": snapshot["effective_regime"],
                "strategy_id": authority["strategy_id"], "strategy_version": authority["version"],
            })
        ):
            raise OpportunityError("Signal source identity or decision hash is inconsistent.")


def _priority(row: Mapping[str, Any]) -> tuple[Decimal, int, Decimal, Decimal, str]:
    priority = row["decision_snapshot"]["features"]["priority"]
    if priority["symbol"] != row["symbol"]:
        raise OpportunityError("Priority symbol is inconsistent.")
    return (
        -_decimal(priority["excess_return_vs_qqq_20"]), -int(priority["confirmation_count"]),
        _decimal(priority["stop_distance_fraction"]),
        -_decimal(priority["median_dollar_volume_20"]), row["symbol"],
    )


def opportunity_exit_guidance(policy: str) -> str:
    if policy not in {"fixed-10-v1", "conditional-hold-v1"}:
        raise OpportunityError("Unknown exit policy")
    time_rule = (
        "From session 10, extend only with completed-daily trend/progress evidence; "
        "missing data cannot approve extension. Hard exit by session 15 under the bound plan. "
        if policy == "conditional-hold-v1" else
        "Time exit from 15:45 New York on holding session 10. "
    )
    return (
        "Conditional strategy policy, not personalized SELL advice: do not enter after expiry, "
        "a break of pullback low, or a completed daily close below SMA50. After an actual fill, "
        "protect at initial stop. R = actual average entry minus initial stop; at +1.5R reduce "
        "half the shares rounded down. Then ratchet runner stop to at least entry and prior stop, "
        "using highest completed close minus 2 times fixed signal ATR14. " + time_rule +
        "Event, emergency and protective exits take priority; never widen initial stop. "
        "Actual fills, holdings, event data and fresh prices are required. Research policy is "
        "not proof of profitability."
    )


class PostgresOpportunityRepository:
    def __init__(self, factory: sessionmaker[Session]) -> None:
        self._factory = factory

    def latest(self, *, now: datetime) -> OpportunitySnapshot | None:
        if now.tzinfo is None or now.utcoffset() is None:
            raise OpportunityError("now must be timezone-aware.")
        with self._factory() as session, session.begin():
            # Configure before reading: every query observes one immutable database snapshot.
            session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            try:
                return self._latest(session, now.astimezone(UTC))
            except (OpportunityError, ShadowEvidenceError, KeyError, IndexError,
                    TypeError, ValueError, InvalidOperation) as error:
                return OpportunitySnapshot(
                    generated_at=now, status="UNVERIFIED",
                    reasons=("SIGNAL_EVIDENCE_UNAVAILABLE", type(error).__name__),
                    evaluated_symbols=0, items=(),
                )

    def _latest(self, session: Session, now: datetime) -> OpportunitySnapshot | None:
        release_row = session.execute(text("""
            SELECT * FROM paper_universe_releases WHERE created_at<=:now
            ORDER BY signal_session DESC, created_at DESC, id DESC LIMIT 1
        """), {"now": now}).mappings().one_or_none()
        if release_row is None:
            return None
        release = dict(release_row)
        members = _members(release)
        authority_row = session.execute(text("""
            SELECT strategy.*, activation.action, activation.paper_authority,
                   activation.live_authority, parameters.parameters AS strategy_parameters
            FROM paper_strategy_activation_events activation
            JOIN strategy_versions strategy ON strategy.id=activation.strategy_version_id
            LEFT JOIN strategy_parameter_sets parameters
              ON parameters.strategy_version_id=strategy.id
            WHERE activation.occurred_at<=:now
            ORDER BY activation.occurred_at DESC, activation.id DESC LIMIT 1
        """), {"now": now}).mappings().one_or_none()
        if authority_row is None:
            raise OpportunityError("Current strategy authority is unavailable.")
        authority = dict(authority_row)
        if (authority["action"] not in {
            "BASELINE", "PROMOTED", "ROLLED_BACK", "EXPERIMENTAL"
        } or authority["paper_authority"] is not True
            or authority["live_authority"] is not False):
            raise OpportunityError("Current strategy authority is unavailable or frozen.")
        history = session.execute(text("""
            SELECT * FROM market_sessions WHERE session_date<=:signal AND ingested_at<=:now
            ORDER BY session_date DESC LIMIT 252
        """), {"signal": release["signal_session"], "now": now}).mappings().all()
        if (len(history) != 252 or history[0]["session_date"] != release["signal_session"]
            or history[0]["close_at"] > now):
            raise OpportunityError("Signal calendar is incomplete or future-dated.")
        rows = [dict(row) for row in session.execute(text("""
            SELECT evaluation.*, instrument.symbol FROM strategy_evaluations evaluation
            JOIN instruments instrument ON instrument.id=evaluation.instrument_id
            WHERE evaluation.strategy_version_id=:strategy AND evaluation.signal_session=:signal
            ORDER BY instrument.symbol
        """), {"strategy": authority["id"], "signal": release["signal_session"]}).mappings()]
        _validate_evaluations(release, authority, rows, now)
        sessions = [dict(row) for row in session.execute(text("""
            SELECT * FROM market_sessions WHERE session_date>:signal AND ingested_at<=:now
            ORDER BY session_date LIMIT 2
        """), {"signal": release["signal_session"], "now": now}).mappings()]
        windows = entry_windows(sessions)
        qualifying = sorted((row for row in rows if row["status"] in {
            "ACCEPTED", "CAPACITY_SKIPPED"
        }), key=_priority)
        source = FrozenDailyBarsSource(session=session, as_of=now, expected_hashes={
            row["symbol"]: tuple(row["decision_snapshot"]["bar_content_hashes"])
            for row in qualifying
        })
        items: list[Opportunity] = []
        for row in qualifying:
            candidate = row["decision_snapshot"]["candidate"]
            trigger, maximum, stop, low, atr = (_decimal(candidate[key]) for key in (
                "entry_trigger", "maximum_entry", "initial_stop", "pullback_low", "atr14"
            ))
            if (not 0 < stop < trigger <= maximum or low <= 0 or atr <= 0
                or candidate["signal_session"] != release["signal_session"].isoformat()
                or row["decision_snapshot"]["effective_regime"] not in {"GREEN", "YELLOW"}
                or row["decision_snapshot"]["rejection_reasons"]):
                raise OpportunityError("Candidate price conditions are inconsistent.")
            source.daily_bars_response(row["symbol"], history[-1]["session_date"],
                                       release["signal_session"])
            current = self._daily_validity(session, row, now, low)
            if current == "INVALIDATED":
                continue
            status = entry_status(windows, now)
            if current == "UNVERIFIED" and status != "EXPIRED":
                status = "UNVERIFIED"
            policy = (authority.get("strategy_parameters") or {}).get("exit_policy", "fixed-10-v1")
            if policy not in {"fixed-10-v1", "conditional-hold-v1"}:
                raise OpportunityError("Unsupported exit policy; no guidance asserted.")
            conditional_hold = policy == "conditional-hold-v1"
            items.append(Opportunity(
                rank=len(items) + 1, symbol=row["symbol"], evaluation_id=row["id"],
                source_decision_hash=row["decision_hash"], source_input_hash=row["input_hash"],
                signal_session=release["signal_session"], strategy_id=authority["strategy_id"],
                strategy_version=authority["version"], parameter_hash=authority["parameter_hash"],
                signal_status=row["status"], entry_trigger=str(trigger), maximum_entry=str(maximum),
                initial_stop=str(stop), pullback_low=str(low), fixed_signal_atr14=str(atr),
                exit_policy=("conditional-hold-v1" if conditional_hold
                             else "trend-pullback-v1-conditional-exits"),
                exit_guidance=opportunity_exit_guidance(policy),
                valid_from=windows[0].opens_at if windows else None,
                expires_at=windows[-1].closes_at if windows else None, entry_windows=windows,
                entry_status=status,
                rationale="Historical trend-pullback signal. Consider only within the stated "
                "sessions and trigger-to-maximum price range, subject to fresh market and "
                "account checks. Current price, intraday invalidation and real-account "
                "suitability are not verified; this is not a real-money BUY instruction.",
            ))
        return OpportunitySnapshot(
            generated_at=now, status="AVAILABLE",
            reasons=(() if research_release_complete(release)
                     else ("NOMINATION_COVERAGE_INCOMPLETE",)),
            signal_session=release["signal_session"], universe_release_id=release["id"],
            universe_release_hash=release["decision_hash"], strategy_id=authority["strategy_id"],
            strategy_version=authority["version"], parameter_hash=authority["parameter_hash"],
            evaluated_symbols=len(members), items=tuple(items),
        )

    @staticmethod
    def _daily_validity(session: Session, row: Mapping[str, Any], now: datetime,
                        pullback_low: Decimal) -> str:
        # Later completed daily evidence can invalidate an old signal; absence cannot
        # be interpreted as renewed validity. Intraday conditions remain explicitly unchecked.
        bars = session.execute(text("""
            WITH history AS (
              SELECT session_date FROM market_sessions
              WHERE session_date<=:signal AND close_at<=:now AND ingested_at<=:now
              ORDER BY session_date DESC LIMIT 50
            ), later AS (
              SELECT session_date FROM market_sessions
              WHERE session_date>:signal AND close_at<=:now AND ingested_at<=:now
              ORDER BY session_date LIMIT 2
            ), available AS (
              SELECT session_date, close, low, ingested_at AS source_at, raw_content_hash
              FROM daily_bars WHERE instrument_id=:instrument AND provider='massive'
                AND adjustment_basis='split-adjusted-dividend-unadjusted'
                AND quality_status='VALID' AND is_complete=true
              UNION ALL
              SELECT session_date, close, low, observed_at, raw_content_hash
              FROM daily_bar_revisions WHERE instrument_id=:instrument AND provider='massive'
                AND adjustment_basis='split-adjusted-dividend-unadjusted'
            )
            SELECT calendar.session_date, bar.close, bar.low FROM
              (SELECT * FROM history UNION ALL SELECT * FROM later) calendar
            LEFT JOIN LATERAL (
              SELECT close, low FROM available WHERE session_date=calendar.session_date
                AND source_at<=:now ORDER BY source_at DESC, raw_content_hash DESC LIMIT 1
            ) bar ON true ORDER BY calendar.session_date
        """), {"instrument": row["instrument_id"], "now": now,
                "signal": row["signal_session"]}).mappings().all()
        if not bars or bars[-1]["session_date"] <= row["signal_session"]:
            return "SIGNAL_DATE_ONLY"
        if len(bars) < 51 or any(bar["close"] is None for bar in bars):
            return "UNVERIFIED"
        closes = [_decimal(bar["close"]) for bar in bars]
        for index, bar in enumerate(bars):
            if bar["session_date"] > row["signal_session"] and (
                _decimal(bar["low"]) <= pullback_low
                or closes[index] < sum(closes[index-49:index+1]) / Decimal(50)
            ):
                return "INVALIDATED"
        return "DAILY_ONLY"


def latest_signal_opportunities(settings: Settings, now: datetime | None = None
                                ) -> OpportunitySnapshot | None:
    return PostgresOpportunityRepository(build_session_factory(settings)).latest(
        now=now or datetime.now(UTC)
    )
