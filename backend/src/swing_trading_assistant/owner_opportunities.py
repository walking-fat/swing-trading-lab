"""Owner manual reference ledger; never broker truth or execution authority."""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import text
from sqlalchemy.orm import Session

from swing_trading_assistant.opportunities import Opportunity, OpportunitySnapshot


class ReferenceBudget(BaseModel):
    """Absolute USD assumptions, deliberately below existing per-position caps."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    cash: Decimal = Field(default=Decimal("100000"), gt=0, le=100000)
    per_position_notional: Decimal = Field(default=Decimal("5000"), gt=0, le=5000)
    per_position_risk: Decimal = Field(default=Decimal("100"), gt=0, le=100)
    total_notional: Decimal = Field(default=Decimal("15000"), gt=0, le=15000)
    total_risk: Decimal = Field(default=Decimal("300"), gt=0, le=300)
    max_positions: int = Field(default=3, ge=1, le=3)

    @model_validator(mode="after")
    def caps(self) -> ReferenceBudget:
        if (
            self.per_position_notional > self.cash * Decimal("0.05")
            or self.per_position_risk > self.cash * Decimal("0.001")
            or self.total_notional > self.cash * Decimal("0.15")
            or self.total_risk > self.cash * Decimal("0.003")
        ):
            raise ValueError("reference limits exceed conservative cash-relative caps")
        return self


class ManualFeedback(BaseModel):
    """Append-only user attestation. Fill events are incremental, never cumulative."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    external_id: str = Field(min_length=1, max_length=128)
    allocation_id: uuid.UUID
    kind: Literal["BUY_FILL", "SELL_FILL", "UNFILLED", "CANCEL_REMAINDER"]
    occurred_at: AwareDatetime
    quantity: Decimal = Field(default=Decimal(0), ge=0)
    price: Decimal = Field(default=Decimal(0), ge=0)
    fees: Decimal = Field(default=Decimal(0), ge=0)
    user_confirmed: Literal[True]
    source: Literal["USER_ATTESTED_MANUAL"] = "USER_ATTESTED_MANUAL"

    @model_validator(mode="after")
    def fill(self) -> ManualFeedback:
        values = (self.quantity, self.price, self.fees)
        if any(not value.is_finite() for value in values):
            raise ValueError("finite amounts required")
        if self.kind.endswith("FILL"):
            if self.quantity <= 0 or self.price <= 0:
                raise ValueError("fill needs positive quantity and price")
        elif any(values):
            raise ValueError("non-fill feedback cannot include amounts")
        return self


def setup_key(item: Opportunity) -> str:
    # Across reports and corrected evidence, one symbol/session/strategy owns one budget.
    return hashlib.sha256(
        f"{item.strategy_id}:{item.strategy_version}:{item.parameter_hash}:"
        f"{item.symbol}:{item.signal_session}".encode()
    ).hexdigest()


def reference_quantity(
    item: Opportunity, budget: ReferenceBudget, used_cash: Decimal, used_risk: Decimal
) -> int:
    maximum, stop = Decimal(item.maximum_entry), Decimal(item.initial_stop)
    trigger = Decimal(item.entry_trigger)
    if not all(value.is_finite() for value in (maximum, stop, trigger)):
        return 0
    if not 0 < stop < trigger <= maximum:
        return 0
    cash = min(
        budget.per_position_notional, budget.cash - used_cash, budget.total_notional - used_cash
    )
    risk = min(budget.per_position_risk, budget.total_risk - used_risk)
    return max(0, int(min(cash / maximum, risk / (maximum - stop))))


def qualification(
    session: Session, snapshot: OpportunitySnapshot, now: datetime
) -> tuple[bool, str, str | None]:
    row = (
        session.execute(
            text("""
        SELECT a.id, a.action, a.paper_authority, a.live_authority,
               s.strategy_id, s.version, s.parameter_hash,
               t.status, t.complete, t.promotable, t.trial_hash, t.created_at AS trial_created,
               t.hypothesis_id, p.source_hypothesis_id, p.parameter_hash AS stored_hash,
               p.schema_version, p.parameters, h.complete AS hypothesis_complete,
               h.executable AS hypothesis_executable
        FROM paper_strategy_activation_events a
        JOIN strategy_versions s ON s.id=a.strategy_version_id
        LEFT JOIN strategy_trials t ON t.id=a.trial_id
        LEFT JOIN strategy_parameter_sets p ON p.strategy_version_id=s.id
        LEFT JOIN strategy_hypotheses h ON h.id=t.hypothesis_id
        WHERE a.occurred_at<=:now
        ORDER BY a.occurred_at DESC, a.id DESC LIMIT 1
    """),
            {"now": now},
        )
        .mappings()
        .one_or_none()
    )
    if row is None or (row["strategy_id"], row["version"], row["parameter_hash"]) != (
        snapshot.strategy_id,
        snapshot.strategy_version,
        snapshot.parameter_hash,
    ):
        return False, "CURRENT_STRATEGY_EVIDENCE_MISMATCH", None
    if (
        row["action"] != "PROMOTED"
        or row["paper_authority"] is not True
        or row["live_authority"] is not False
        or row["status"] != "QUALIFIED"
        or row["complete"] is not True
        or row["promotable"] is not True
        or row["trial_created"] is None
        or row["trial_created"] > now
        or row["hypothesis_id"] != row["source_hypothesis_id"]
        or row["stored_hash"] != snapshot.parameter_hash
        or row["hypothesis_complete"] is not True
        or row["hypothesis_executable"] is not False
        or hashlib.sha256(
            json.dumps(
                {"schema_version": row["schema_version"], "parameters": row["parameters"]},
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        != snapshot.parameter_hash
    ):
        return False, "STRATEGY_NOT_QUALIFIED_RESEARCH_ONLY", None
    return True, "QUALIFIED_PAPER_EVIDENCE_MANUAL_CHECKS_REQUIRED", str(row["trial_hash"])


def _lock(session: Session) -> None:
    session.execute(text("SELECT pg_advisory_xact_lock(7310036)"))


def prepare_references(
    session: Session,
    snapshot: OpportunitySnapshot | None,
    *,
    now: datetime,
    budget: ReferenceBudget | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """Called inside notifier transaction; serializes all reports and feedback."""
    budget = budget or ReferenceBudget.model_validate_json(
        os.environ.get("OWNER_REFERENCE_BUDGET_JSON", "{}")
    )
    _lock(session)
    # Clock read after the potentially blocking lock, never the earlier cycle timestamp.
    now = max(now, session.execute(text("SELECT clock_timestamp()")).scalar_one())
    if snapshot is None or snapshot.status != "AVAILABLE":
        return [], "SIGNAL_EVIDENCE_UNAVAILABLE; " + ledger_status(session, now=now)
    qualified, reason, evidence_hash = qualification(session, snapshot, now)
    if not qualified:
        return [], reason + "; " + ledger_status(session, now=now)
    rows = [
        dict(row)
        for row in session.execute(
            text("SELECT * FROM owner_reference_allocations ORDER BY created_at, id")
        ).mappings()
    ]
    by_key = {row["setup_key"]: row for row in rows}
    occupied = [row for row in rows if row["state"] != "RELEASED"]
    cash = sum((row["reserved_cash"] for row in occupied), Decimal(0))
    risk = sum((row["reserved_risk"] for row in occupied), Decimal(0))
    symbols = {row["symbol"] for row in occupied}
    result: list[dict[str, Any]] = []
    for item in snapshot.items:
        if (
            item.entry_status in {"EXPIRED", "UNVERIFIED"}
            or item.expires_at is None
            or now >= item.expires_at
            or not item.entry_windows
        ):
            continue
        key = setup_key(item)
        if key in by_key:
            old = by_key[key]
            if (
                old["state"] == "RESERVED"
                and old["source"]["opportunity"]["source_decision_hash"]
                == item.source_decision_hash
                and cash <= min(budget.cash, budget.total_notional)
                and risk <= budget.total_risk
                and len(occupied) <= budget.max_positions
                and old["reserved_cash"] <= budget.per_position_notional
                and old["reserved_risk"] <= budget.per_position_risk
            ):
                result.append(dict(old))
            continue
        if item.symbol in symbols or len(occupied) >= budget.max_positions:
            continue
        quantity = reference_quantity(item, budget, cash, risk)
        if not quantity:
            continue
        reserved_cash = quantity * Decimal(item.maximum_entry)
        reserved_risk = quantity * (Decimal(item.maximum_entry) - Decimal(item.initial_stop))
        source = {
            "schema_version": "owner-manual-reference-v1",
            "opportunity": item.model_dump(mode="json"),
            "qualification_hash": evidence_hash,
            "quantity": quantity,
            "budget": budget.model_dump(mode="json"),
            "performance_series": "ADVICE_ONLY_NO_ASSUMED_FILL",
        }
        row = {
            "id": uuid.uuid4(),
            "setup_key": key,
            "symbol": item.symbol,
            "source": source,
            "reserved_cash": reserved_cash,
            "reserved_risk": reserved_risk,
            "state": "RESERVED",
            "created_at": now,
        }
        session.execute(
            text("""
            INSERT INTO owner_reference_allocations
            (id, setup_key, symbol, source, reserved_cash, reserved_risk, state, created_at)
            VALUES (:id,:setup_key,:symbol,CAST(:source AS jsonb),:reserved_cash,
                    :reserved_risk,:state,:created_at)
        """),
            {**row, "source": json.dumps(source)},
        )
        occupied.append(row)
        symbols.add(item.symbol)
        cash += reserved_cash
        risk += reserved_risk
        result.append(row)
    occupancy = f"reserved/confirmed ${cash} cash, ${risk} planned risk, {len(occupied)} slots"
    status = reason if result else "NO_QUALIFIED_CURRENT_SETUP_OR_REFERENCE_CAPACITY"
    return result, status + "; " + occupancy + "; " + ledger_status(session, now=now)


def import_feedback(session: Session, feedback: ManualFeedback, *, now: datetime) -> bool:
    """Idempotent import; contradicting duplicate IDs fail closed."""
    _lock(session)
    if feedback.occurred_at > now:
        raise ValueError("future feedback rejected")
    payload = feedback.model_dump(mode="json")
    previous = session.execute(
        text("SELECT payload FROM owner_manual_feedback WHERE external_id=:key"),
        {"key": feedback.external_id},
    ).scalar_one_or_none()
    if previous is not None:
        if previous != payload:
            raise ValueError("feedback identity conflict")
        return False
    allocation = (
        session.execute(
            text("SELECT * FROM owner_reference_allocations WHERE id=:id FOR UPDATE"),
            {"id": feedback.allocation_id},
        )
        .mappings()
        .one()
    )
    if feedback.occurred_at < allocation["created_at"]:
        raise ValueError("feedback predates recommendation")
    if allocation["state"] == "RELEASED":
        raise ValueError("released allocation cannot acquire more fills")
    history: list[dict[str, Any]] = list(
        session.execute(
            text("SELECT payload FROM owner_manual_feedback WHERE allocation_id=:id"),
            {"id": feedback.allocation_id},
        ).scalars()
    )
    if any(
        datetime.fromisoformat(x["occurred_at"].replace("Z", "+00:00")) > feedback.occurred_at
        for x in history
    ):
        raise ValueError("import feedback chronologically")
    bought = sum((Decimal(x["quantity"]) for x in history if x["kind"] == "BUY_FILL"), Decimal(0))
    sold = sum((Decimal(x["quantity"]) for x in history if x["kind"] == "SELL_FILL"), Decimal(0))
    canceled = any(x["kind"] == "CANCEL_REMAINDER" for x in history)
    if feedback.kind == "BUY_FILL" and canceled:
        raise ValueError("entry remainder was confirmed canceled")
    if feedback.kind == "SELL_FILL" and feedback.quantity > bought - sold:
        raise ValueError("sale exceeds user-confirmed holding")
    if feedback.kind == "UNFILLED" and bought:
        raise ValueError("unfilled conflicts with confirmed fills")
    session.execute(
        text("""
        INSERT INTO owner_manual_feedback(id, external_id, allocation_id, payload, recorded_at)
        VALUES (:id,:key,:allocation,CAST(:payload AS jsonb),:now)
    """),
        {
            "id": uuid.uuid4(),
            "key": feedback.external_id,
            "allocation": feedback.allocation_id,
            "payload": json.dumps(payload),
            "now": now,
        },
    )
    bought += feedback.quantity if feedback.kind == "BUY_FILL" else 0
    sold += feedback.quantity if feedback.kind == "SELL_FILL" else 0
    canceled = canceled or feedback.kind == "CANCEL_REMAINDER"
    released = feedback.kind == "UNFILLED" or (canceled and bought == sold)
    # Actual oversizing is recorded truthfully, never discarded to make the budget green.
    fills = [*history, payload]
    cost = sum(
        (
            Decimal(x["quantity"]) * Decimal(x["price"]) + Decimal(x["fees"])
            for x in fills
            if x["kind"] == "BUY_FILL"
        ),
        Decimal(0),
    )
    stop = Decimal(allocation["source"]["opportunity"]["initial_stop"])
    pending = (
        max(Decimal(0), Decimal(allocation["source"]["quantity"]) - bought)
        if not canceled
        else Decimal(0)
    )
    maximum = Decimal(allocation["source"]["opportunity"]["maximum_entry"])
    actual_risk = max(Decimal(0), cost - bought * stop) + pending * (maximum - stop)
    cost += pending * maximum
    session.execute(
        text("""
        UPDATE owner_reference_allocations SET state=:state,
          reserved_cash=:cash, reserved_risk=:risk WHERE id=:id
    """),
        {
            "id": feedback.allocation_id,
            "state": "RELEASED" if released else "USER_FILLED" if bought else "RESERVED",
            "cash": max(allocation["reserved_cash"], cost),
            "risk": max(allocation["reserved_risk"], actual_risk),
        },
    )
    return True


def render_reference_section(
    rows: list[dict[str, Any]], reason: str, *, now: datetime, learning: object = None
) -> str:
    lines = [
        "OWNER MANUAL OPPORTUNITIES — reference sizing, no account connection",
        "Owner-declared at least USD 100,000 cash for new positions; "
        "sizing uses USD 100,000. Not verified balance, equity or buying power. "
        "Default caps: $5,000/$100 planned risk each; $15,000/$300 total; 3 slots. "
        "Unknown execution keeps its allocation, including after expiry.",
    ]
    lines.append("Reference status: " + reason)
    if not rows:
        lines.append(
            f"No qualified manual opportunity: {reason}. Research is not an entry instruction."
        )
    for row in rows:
        source = row["source"]
        item = Opportunity.model_validate(source["opportunity"])
        if item.expires_at is None or now >= item.expires_at:
            lines.append(
                f"{item.symbol}: EXPIRED; do not enter; confirm unfilled/fills to reconcile."
            )
            continue
        windows = "; ".join(
            f"{w.opens_at.isoformat()} to {w.closes_at.isoformat()}" for w in item.entry_windows
        )
        lines.append(
            f"{item.symbol}: CONDITIONAL MANUAL ENTRY; trend-pullback signal "
            f"from {item.signal_session}, strategy {item.strategy_version}. "
            f"Entry {item.entry_trigger}–{item.maximum_entry} USD, never above maximum; "
            f"stop {item.initial_stop}; up to {source['quantity']} shares / "
            f"${row['reserved_cash']} at maximum, planned risk ${row['reserved_risk']}. "
            f"Sessions (UTC): {windows}; expires {item.expires_at.isoformat()}. "
            f"Qualification: current PROMOTED strategy with linked QUALIFIED trial. "
            f"Evidence {source['qualification_hash']}; "
            f"reference ID {row['id']} (same ID retains its allocation). "
            f"Invalid if price breaks pullback low {item.pullback_low}. "
            f"Exit guidance: {item.exit_guidance}. "
            "Price change since signal: UNKNOWN; latest quote not verified."
        )
    lines.append(
        "Before manual entry: verify remaining settled cash, existing holdings and "
        "concentration, fresh price, earnings/events and setup. Price below trigger, "
        "above maximum, break of pullback low, daily close below SMA50, changed "
        "events or expired window: do not enter; wait for reassessment. Delayed entry "
        "requires all checks again, same maximum and expiry; never chase or widen stop. "
        "Actual holdings and external manual activity are UNKNOWN unless user reported; "
        "no balance/concentration guarantee; stop gaps can exceed planned risk. "
        "Advice is not a fill; report incremental actual fills or confirmed unfilled."
    )
    if isinstance(learning, dict):
        reasons = learning.get("reason_codes", [])
        conditions = learning.get("next_conditions", [])
        if not conditions and isinstance(learning.get("next_condition"), str):
            conditions = [learning["next_condition"]]
        if isinstance(reasons, list) and isinstance(conditions, list):
            lines.append(
                "Learning wait: "
                + "; ".join(str(x) for x in reasons[:3])[:240]
                + ". Next: "
                + "; ".join(str(x) for x in conditions[:2])[:240]
            )
        lines.append(
            "Learning gate: " + str(learning.get("authoritative_gate_status", "UNKNOWN"))[:100]
            + "; prerequisite research eligible: "
            + str(learning.get("prerequisite_research_eligible", "UNKNOWN"))[:20]
            + "; wait reasons: " + str(learning.get("wait_reasons", []))[:240]
        )
    return "\n".join(lines)


def withdrawal_status(row: Any, *, now: datetime) -> str:
    if row["state"] != "RESERVED":
        return str(row["state"])
    expiry = datetime.fromisoformat(
        row["source"]["opportunity"]["expires_at"].replace("Z", "+00:00")
    )
    return "EXPIRED_EXECUTION_UNKNOWN" if now >= expiry else "EVIDENCE_OR_BUDGET_CHANGED"


def render_withdrawal(row: Any, reason: str, *, now: datetime) -> str:
    status = withdrawal_status(row, now=now)
    return (
        f"Manual opportunity {row['symbol']} — reference {row['id']}: {status}. "
        "The prior entry instruction is withdrawn; do not enter from the old email. "
        + (
            "Reference allocation released after user confirmation. "
            if row["state"] == "RELEASED"
            else "Funds remain conservatively reserved; confirm actual fills/unfilled status. "
        )
        + f"Current check: {reason}. No account connected; no actual sale implied."
    )


def ledger_status(session: Session, *, now: datetime) -> str:
    rows = session.execute(
        text(
            "SELECT * FROM owner_reference_allocations "
            "WHERE state<>'RELEASED' ORDER BY created_at,id"
        )
    ).mappings()
    states = []
    for row in rows:
        expiry = datetime.fromisoformat(
            row["source"]["opportunity"]["expires_at"].replace("Z", "+00:00")
        )
        status = "EXPIRED_EXECUTION_UNKNOWN" if now >= expiry else "RESERVED_UNCONFIRMED"
        if row["state"] == "USER_FILLED":
            status = "USER_ATTESTED_HOLDING"
        states.append(f"{row['symbol']} {status} (${row['reserved_cash']}, ref {row['id']})")
    return "Outstanding: " + ("; ".join(states) if states else "none")
