"""Offline fixture-only account review. No broker clients or execution capability.

Reuses signal Opportunity contracts and SQLAlchemy, but keeps synthetic records in
an explicitly selected local file, never the Paper performance database.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import Column, MetaData, String, Table, UniqueConstraint, create_engine, select
from sqlalchemy.engine import URL, Connection

from swing_trading_assistant.opportunities import Opportunity, entry_status

Money = Annotated[Decimal, Field(ge=0, allow_inf_nan=False)]
Positive = Annotated[Decimal, Field(gt=0, allow_inf_nan=False)]
Symbol = Annotated[str, Field(pattern=r"^[A-Z][A-Z0-9.-]{0,14}$")]
Account = Annotated[str, Field(pattern=r"^[a-zA-Z0-9:_-]{1,80}$")]
DataOrigin = Literal["FIXTURE", "MANUAL_IMPORT", "BROKER_READ_ONLY"]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class TaxLot(Contract):
    lot_id: str = Field(min_length=1, max_length=100)
    quantity: Positive
    total_cost: Money
    acquired_at: AwareDatetime


class Holding(Contract):
    symbol: Symbol
    quantity: Positive
    management: Literal["LONG_TERM", "STRATEGY", "UNKNOWN"]
    total_cost: Money | None = None
    market_value: Money | None = None
    tax_lots: tuple[TaxLot, ...] | None = None

    @model_validator(mode="after")
    def lots_match(self) -> Holding:
        if self.tax_lots is not None and (
            len({lot.lot_id for lot in self.tax_lots}) != len(self.tax_lots)
            or sum(lot.quantity for lot in self.tax_lots) != self.quantity
            or (self.total_cost is not None
                and sum(lot.total_cost for lot in self.tax_lots) != self.total_cost)
        ):
            raise ValueError("Tax lots do not reconcile to the holding")
        return self


class PendingOrder(Contract):
    order_id: str = Field(min_length=1, max_length=100)
    symbol: Symbol
    side: Literal["BUY", "SELL"]
    remaining_quantity: Positive


class AccountSnapshot(Contract):
    snapshot_id: UUID
    account_id: Account
    dataset: DataOrigin
    currency: Literal["USD"] = "USD"
    account_kind: Literal["PAPER", "LIVE"]
    broker: Literal["ROBINHOOD", "ALPACA"]
    observed_at: AwareDatetime
    completeness: Literal["COMPLETE", "PARTIAL"]
    holdings: tuple[Holding, ...] | None
    pending_orders: tuple[PendingOrder, ...] | None
    cash: Money | None
    buying_power: Money | None

    @model_validator(mode="after")
    def complete_means_known(self) -> AccountSnapshot:
        if self.completeness == "COMPLETE" and (
            self.holdings is None or self.pending_orders is None
            or (self.cash is None and self.buying_power is None)
        ):
            raise ValueError("Complete snapshot lacks account facts")
        if len({h.symbol for h in self.holdings or ()}) != len(self.holdings or ()):
            raise ValueError("Duplicate holding symbol")
        if len({o.order_id for o in self.pending_orders or ()}) != len(self.pending_orders or ()):
            raise ValueError("Duplicate pending order")
        if any(lot.acquired_at > self.observed_at
               for h in self.holdings or () for lot in h.tax_lots or ()):
            raise ValueError("Future tax lot")
        return self


class Mandate(Contract):
    mandate_id: str = Field(min_length=1, max_length=100)
    horizon: Literal["SWING", "LONG_TERM"] | None = None
    risk_budget_per_trade: Positive | None = None
    cash_reserve: Money | None = None
    non_sale_symbols: tuple[Symbol, ...] | None = None


class ResearchRecord(Contract):
    recommendation_id: UUID
    signal_origin: Literal["FIXTURE_RESEARCH", "PAPER_RESEARCH", "MANUAL_RESEARCH"]
    signal: Opportunity
    evidence_gaps: tuple[str, ...] = Field(default=(), max_length=20)
    invalidation_rules: tuple[str, ...] = Field(min_length=1, max_length=20)

    @model_validator(mode="after")
    def coherent_signal(self) -> ResearchRecord:
        s = self.signal
        prices = tuple(Decimal(v) for v in (s.initial_stop, s.entry_trigger, s.maximum_entry))
        if not all(p.is_finite() and p > 0 for p in prices) or not (
            prices[0] < prices[1] <= prices[2]
        ):
            raise ValueError("Invalid conditional price levels")
        if not s.strategy_id or not s.strategy_version or not s.rationale or not s.exit_guidance:
            raise ValueError("Signal lacks strategy identity or rationale")
        if len(s.entry_windows) != 2 or any(w.opens_at >= w.closes_at for w in s.entry_windows):
            raise ValueError("Signal requires canonical session windows")
        if (s.entry_windows[0].closes_at >= s.entry_windows[1].opens_at
            or s.valid_from != s.entry_windows[0].opens_at
            or s.expires_at != s.entry_windows[-1].closes_at):
            raise ValueError("Inconsistent signal windows")
        return self


class FixtureImport(Contract):
    schema_version: Literal["account-review-fixture-v1"] = "account-review-fixture-v1"
    snapshot: AccountSnapshot
    mandate: Mandate
    recommendations: tuple[ResearchRecord, ...] = Field(max_length=100)


class ReviewEvent(Contract):
    event_id: UUID
    account_id: Account
    recommendation_id: UUID
    dataset: DataOrigin
    account_kind: Literal["PAPER", "LIVE"]
    occurred_at: AwareDatetime
    kind: Literal["DECISION", "FILL", "OUTCOME"]
    note: str = Field(min_length=1, max_length=1000)
    decision: Literal["APPROVED", "REJECTED", "DEFERRED", "NOT_EXECUTED"] | None = None
    execution_id: str | None = Field(default=None, min_length=1, max_length=100)
    side: Literal["BUY", "SELL"] | None = None
    quantity: Positive | None = None
    price: Positive | None = None
    fees: Money | None = None
    related_execution_ids: tuple[str, ...] = ()

    @model_validator(mode="after")
    def event_shape(self) -> ReviewEvent:
        fill = (self.execution_id, self.side, self.quantity, self.price, self.fees)
        if self.kind == "FILL":
            if any(v is None for v in fill) or self.decision or self.related_execution_ids:
                raise ValueError("Fill requires exact simulated execution facts only")
        elif any(v is not None for v in fill):
            raise ValueError("Non-fill contains execution facts")
        if (self.kind == "DECISION") != (self.decision is not None):
            raise ValueError("Decision event shape mismatch")
        if self.kind != "OUTCOME" and self.related_execution_ids:
            raise ValueError("Only outcome events link executions")
        if len(set(self.related_execution_ids)) != len(self.related_execution_ids):
            raise ValueError("Duplicate outcome execution reference")
        return self


metadata = MetaData()
records = Table(
    "fixture_account_review_v1", metadata,
    Column("account_id", String, primary_key=True),
    Column("kind", String, primary_key=True),
    Column("record_id", String, primary_key=True),
    Column("execution_key", String, nullable=True),
    Column("payload", String, nullable=False),
    UniqueConstraint("account_id", "execution_key"),
)


def _encode(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


class FixtureReviewStore:
    """One explicit local SQLite file; no settings, broker or tool injection points."""

    def __init__(self, path: Path) -> None:
        if path.suffix != ".sqlite" or path.is_symlink():
            raise ValueError("Use an explicit local .sqlite fixture file")
        self.engine = create_engine(URL.create("sqlite", database=str(path.resolve())))
        metadata.create_all(self.engine)

    def close(self) -> None:
        self.engine.dispose()

    @staticmethod
    def _put(c: Connection, account: str, kind: str, key: str, payload: dict[str, Any],
             execution_key: str | None = None) -> None:
        encoded = _encode(payload)
        query = select(records.c.payload).where(
            records.c.account_id == account, records.c.kind == kind, records.c.record_id == key,
        )
        previous = c.execute(query).scalar_one_or_none()
        if previous is not None:
            if previous != encoded:
                raise ValueError("Immutable record conflict")
            return
        c.execute(records.insert().values(account_id=account, kind=kind, record_id=key,
                                         execution_key=execution_key, payload=encoded))

    @staticmethod
    def _get(c: Connection, account: str, kind: str, key: str) -> dict[str, Any]:
        value = c.execute(select(records.c.payload).where(
            records.c.account_id == account, records.c.kind == kind, records.c.record_id == key,
        )).scalar_one_or_none()
        if value is None:
            raise ValueError("Account-scoped record not found")
        result: dict[str, Any] = json.loads(value)
        return result

    def import_fixture(self, bundle: FixtureImport, *, now: datetime) -> None:
        snapshot = bundle.snapshot
        if snapshot.dataset != "FIXTURE" or not snapshot.account_id.startswith("fixture:"):
            raise ValueError("This offline adapter accepts explicitly namespaced fixtures only")
        if now.tzinfo is None or snapshot.observed_at > now:
            raise ValueError("Snapshot timestamp is in the future")
        with self.engine.begin() as c:
            # Account identity cannot silently switch Paper/Live or broker.
            self._put(c, snapshot.account_id, "ACCOUNT", snapshot.account_id,
                      {"account_kind": snapshot.account_kind, "broker": snapshot.broker})
            self._put(c, snapshot.account_id, "SNAPSHOT", str(snapshot.snapshot_id),
                      snapshot.model_dump(mode="json"))
            for r in bundle.recommendations:
                self._put(c, snapshot.account_id, "RECOMMENDATION", str(r.recommendation_id), {
                    "snapshot_id": str(snapshot.snapshot_id),
                    "mandate": bundle.mandate.model_dump(mode="json"),
                    "research": r.model_dump(mode="json"),
                })

    def record_event(self, event: ReviewEvent, *, now: datetime) -> None:
        if event.dataset != "FIXTURE" or not event.account_id.startswith("fixture:"):
            raise ValueError("This offline adapter accepts fixture events only")
        if now.tzinfo is None or event.occurred_at > now:
            raise ValueError("Future event")
        with self.engine.begin() as c:
            r = self._get(c, event.account_id, "RECOMMENDATION", str(event.recommendation_id))
            s = AccountSnapshot.model_validate(self._get(
                c, event.account_id, "SNAPSHOT", r["snapshot_id"],
            ))
            if event.account_kind != s.account_kind or event.occurred_at < s.observed_at:
                raise ValueError("Event account provenance or time mismatch")
            events = self._events(c, event.account_id, event.recommendation_id)
            known = {e.execution_id for e in events
                     if e.kind == "FILL" and e.occurred_at <= event.occurred_at}
            if not set(event.related_execution_ids) <= known:
                raise ValueError("Outcome references unknown account/recommendation executions")
            self._put(c, event.account_id, "EVENT", str(event.event_id),
                      event.model_dump(mode="json"), event.execution_id)

    @staticmethod
    def _events(c: Connection, account: str, recommendation_id: UUID) -> list[ReviewEvent]:
        rows: list[str] = list(c.execute(select(records.c.payload).where(
            records.c.account_id == account, records.c.kind == "EVENT",
        )).scalars())
        events = [ReviewEvent.model_validate_json(row) for row in rows]
        return sorted((e for e in events if e.recommendation_id == recommendation_id),
                      key=lambda e: (e.occurred_at, str(e.event_id)))

    def review(self, account: str, *, now: datetime) -> dict[str, Any]:
        if now.tzinfo is None:
            raise ValueError("Review requires an aware time")
        with self.engine.connect() as c:
            identity = self._get(c, account, "ACCOUNT", account)
            rows: list[str] = list(c.execute(select(records.c.payload).where(
                records.c.account_id == account, records.c.kind == "RECOMMENDATION",
            )).scalars())
            snapshot_rows: list[str] = list(c.execute(
                select(records.c.payload).where(records.c.account_id == account,
                                               records.c.kind == "SNAPSHOT"),
            ).scalars())
            snapshots = [AccountSnapshot.model_validate_json(raw) for raw in snapshot_rows]
            latest = max(snapshots, key=lambda s: (s.observed_at, str(s.snapshot_id)))
            items = []
            for raw in rows:
                row = json.loads(raw)
                research = ResearchRecord.model_validate(row["research"])
                snapshot = AccountSnapshot.model_validate(self._get(
                    c, account, "SNAPSHOT", row["snapshot_id"],
                ))
                mandate = Mandate.model_validate(row["mandate"])
                events = self._events(c, account, research.recommendation_id)
                items.append(assess_recommendation(
                    research, snapshot, mandate, events, now,
                    superseded=snapshot.snapshot_id != latest.snapshot_id,
                ))
        return {"schema_version": "account-review-fixture-v1", "dataset": "FIXTURE",
                "account_id": account, **identity, "execution_authority": False,
                "production_performance_eligible": False, "reviewed_at": now.isoformat(),
                "latest_snapshot": latest.model_dump(mode="json"),
                "snapshot_status": _snapshot_gaps(latest, now),
                "portfolio_analysis": analyze_portfolio(latest, now=now),
                "recommendations": sorted(items, key=lambda r: r["recommendation_id"])}


def _snapshot_gaps(s: AccountSnapshot, now: datetime) -> list[str]:
    gaps = []
    if not timedelta(0) <= now - s.observed_at < timedelta(minutes=10):
        gaps.append("ACCOUNT_SNAPSHOT_STALE_OR_FUTURE")
    if s.completeness != "COMPLETE":
        gaps.append("ACCOUNT_SNAPSHOT_PARTIAL")
    for name in ("holdings", "pending_orders"):
        if getattr(s, name) is None:
            gaps.append(name.upper() + "_UNKNOWN")
    if s.cash is None:
        gaps.append("CASH_UNKNOWN")
    if s.buying_power is None:
        gaps.append("BUYING_POWER_UNKNOWN")
    return gaps


def analyze_portfolio(snapshot: AccountSnapshot, *, now: datetime) -> dict[str, Any]:
    """Descriptive as-of exposure, not a signal to trade or an inferred current valuation."""
    if now.tzinfo is None:
        raise ValueError("Analysis requires aware time")
    holdings = snapshot.holdings
    total = (sum((h.market_value or Decimal(0) for h in holdings), Decimal(0))
             if holdings is not None and all(h.market_value is not None for h in holdings)
             else None)
    return {
        "data_origin": snapshot.dataset, "observed_at": snapshot.observed_at.isoformat(),
        "evidence_gaps": _snapshot_gaps(snapshot, now),
        "position_count": len(holdings) if holdings is not None else None,
        "long_term_symbols": [h.symbol for h in holdings or () if h.management == "LONG_TERM"],
        "strategy_symbols": [h.symbol for h in holdings or () if h.management == "STRATEGY"],
        "unclassified_symbols": [h.symbol for h in holdings or () if h.management == "UNKNOWN"],
        "as_of_total_holdings_value": str(total) if total is not None else None,
        "as_of_holdings_weights": {
            h.symbol: str(h.market_value / total) for h in holdings or ()
            if h.market_value is not None and total is not None and total > 0
        },
        "pending_order_count": (len(snapshot.pending_orders)
                                if snapshot.pending_orders is not None else None),
        "interpretation": "As-of holdings weights exclude cash; no suitability or trade decision.",
    }


def assess_recommendation(r: ResearchRecord, s: AccountSnapshot, m: Mandate,
                          events: list[ReviewEvent], now: datetime, *,
                          superseded: bool = False) -> dict[str, Any]:
    """Reusable deterministic query service; never authorizes account actions."""
    if now.tzinfo is None or any(
        e.account_id != s.account_id or e.account_kind != s.account_kind
        or e.dataset != s.dataset or e.recommendation_id != r.recommendation_id for e in events
    ):
        raise ValueError("Review event provenance mismatch")
    gaps = _snapshot_gaps(s, now) + list(r.evidence_gaps)
    if superseded:
        gaps.append("SNAPSHOT_SUPERSEDED")
    if m.horizon is None:
        gaps.append("HORIZON_UNKNOWN")
    elif m.horizon != "SWING":
        gaps.append("SIGNAL_MANDATE_MISMATCH")
    if m.risk_budget_per_trade is None:
        gaps.append("RISK_BUDGET_UNKNOWN")
    if m.cash_reserve is None:
        gaps.append("CASH_NEEDS_UNKNOWN")
    held = next((h for h in s.holdings or () if h.symbol == r.signal.symbol), None)
    if held is not None and held.management != "STRATEGY":
        gaps.append("EXISTING_HOLDING_NOT_SWING_MANAGED")
    if m.non_sale_symbols is None:
        gaps.append("NON_SALE_CONSTRAINTS_UNKNOWN")
    elif r.signal.symbol in m.non_sale_symbols:
        gaps.append("OWNER_NON_SALE_CONSTRAINT")
    if any(o.symbol == r.signal.symbol for o in s.pending_orders or ()):
        gaps.append("PENDING_ORDER_REQUIRES_REVIEW")
    if held is not None and held.total_cost is None:
        gaps.append("COST_BASIS_UNKNOWN")
    if held is not None and held.tax_lots is None:
        gaps.append("TAX_LOTS_UNKNOWN")
    gaps.append("CURRENT_PRICE_UNVERIFIED")
    if s.account_kind == "LIVE":
        gaps.append("LIVE_SUITABILITY_NOT_ASSESSED")
    if s.dataset == "FIXTURE":
        gaps.append("FIXTURE_NOT_VERIFIED_ACCOUNT_DATA")
    visible = sorted((e for e in events if e.occurred_at <= now),
                     key=lambda e: (e.occurred_at, str(e.event_id)))
    decisions = [e for e in visible if e.kind == "DECISION"]
    fills = [e for e in visible if e.kind == "FILL"]
    latest_decisions = {e.decision for e in decisions
                        if e.occurred_at == decisions[-1].occurred_at} if decisions else set()
    owner_decision = (next(iter(latest_decisions)) if len(latest_decisions) == 1
                      else "AMBIGUOUS" if latest_decisions else "UNDECIDED")
    discrepancies = set()
    for fill in fills:
        prior = [e for e in decisions if e.occurred_at <= fill.occurred_at]
        last = ({e.decision for e in prior if e.occurred_at == prior[-1].occurred_at}
                if prior else set())
        if last != {"APPROVED"}:
            discrepancies.add("FILL_WITHOUT_UNAMBIGUOUS_PRIOR_OWNER_APPROVAL")
        if fill.side == "BUY" and not any(
            w.opens_at <= fill.occurred_at < w.closes_at for w in r.signal.entry_windows
        ):
            discrepancies.add("FILL_OUTSIDE_SIGNAL_ENTRY_WINDOW")
    return {"recommendation_id": str(r.recommendation_id), "dataset": s.dataset,
            "signal_origin": r.signal_origin,
            "snapshot_id": str(s.snapshot_id), "source_observed_at": s.observed_at.isoformat(),
            "signal": {**r.signal.model_dump(mode="json"),
                       "entry_status": entry_status(r.signal.entry_windows, now)},
            "mandate": m.model_dump(mode="json"),
            "window_status": entry_status(r.signal.entry_windows, now),
            "invalidation_rules": r.invalidation_rules, "evidence_gaps": sorted(set(gaps)),
            "action": "RESEARCH_ONLY", "execution_authority": False,
            "executable_quantity": None, "llm_analysis": None,
            "llm_analysis_status": "NOT_REQUESTED",
            "portfolio_impact": {"existing_holding": held.model_dump(mode="json") if held else None,
                                 "additional_exposure": "NOT_SIZED",
                                 "holding_stop_or_clock_modified": False},
            "owner_decision": owner_decision, "execution_discrepancies": sorted(discrepancies),
            "exit_policy_assessment": "UNAVAILABLE_NO_VERIFIED_EXIT_EVIDENCE",
            "execution_status": "FILLS_RECORDED" if fills else "NOT_EXECUTED",
            "events": [e.model_dump(mode="json") for e in visible],
            "outcome": {"fill_count": len(fills), "data_origin": s.dataset,
                        "net_cash_flow": str(sum(
                            ((Decimal(1) if e.side == "SELL" else Decimal(-1))
                             * (e.quantity or 0) * (e.price or 0) - (e.fees or 0)
                             for e in fills), Decimal(0))),
                        "realized_profit": None,
                        "note": "Cash flow is not profit; no verified lot matching or returns."}}
