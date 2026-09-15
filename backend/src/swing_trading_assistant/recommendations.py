"""Typed Paper lifecycle references, distinct from signal-led opportunities."""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import text
from sqlalchemy.orm import Session

RECOMMENDATION_SCHEMA_VERSION: Literal["owner-recommendations-v1"] = (
    "owner-recommendations-v1"
)
RECOMMENDATION_SNAPSHOT_MAX_AGE = timedelta(minutes=10)
RECOMMENDATION_RANKING_RULE: Literal[
    "SELL_THEN_BUY_THEN_HOLD_THEN_WATCH;STRATEGY_PRIORITY;SYMBOL"
] = (
    "SELL_THEN_BUY_THEN_HOLD_THEN_WATCH;STRATEGY_PRIORITY;SYMBOL"
)


class RecommendationContractError(ValueError):
    """Raised when recommendation evidence violates its safety contract."""


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class PaperHoldingContext(_StrictModel):
    """As-of broker quantities, not an inference that unavailable shares have stops."""

    exit_phase: str = Field(min_length=1, max_length=64)
    observed_at: AwareDatetime | None
    quantity_evidence_status: Literal["VERIFIED", "UNVERIFIED"]
    held_quantity: str | None
    available_quantity: str | None
    broker_unavailable_quantity: str | None
    protection_status: Literal["UNKNOWN"] = "UNKNOWN"
    reservation_reason: Literal["UNKNOWN"] = "UNKNOWN"

    @model_validator(mode="after")
    def _validate_quantities(self) -> PaperHoldingContext:
        values = (self.held_quantity, self.available_quantity, self.broker_unavailable_quantity)
        if self.quantity_evidence_status == "UNVERIFIED":
            if any(value is not None for value in values):
                raise ValueError("Unverified current holding quantities must remain unknown")
            return self
        if self.observed_at is None or any(value is None for value in values):
            raise ValueError("Verified holding quantities lack observation evidence")
        try:
            held, available, unavailable = (Decimal(str(value)) for value in values)
            valid = (all(value.is_finite() for value in (held, available, unavailable))
                     and held > 0 and available >= 0 and unavailable >= 0
                     and available + unavailable == held)
        except InvalidOperation:
            valid = False
        if not valid:
            raise ValueError("Holding quantity accounting is invalid")
        return self


def paper_holding_context(
    position: Mapping[str, Any], *, checkpoint_verified: bool, observed_at: datetime | None,
) -> PaperHoldingContext:
    """Use the joined complete checkpoint; never identify stop reservation from qty alone."""
    held = available = unavailable = None
    if checkpoint_verified and observed_at is not None:
        try:
            quantity = Decimal(str(position.get("quantity")))
            sellable = Decimal(str(position.get("available_quantity")))
            if quantity.is_finite() and sellable.is_finite() and quantity > 0 and (
                Decimal(0) <= sellable <= quantity
            ):
                held, available = format(quantity, "f"), format(sellable, "f")
                unavailable = format(quantity - sellable, "f")
        except (InvalidOperation, ValueError):
            pass
    phase = position.get("exit_phase")
    return PaperHoldingContext(
        exit_phase=phase if isinstance(phase, str) and 0 < len(phase) <= 64 else "UNAVAILABLE",
        observed_at=observed_at,
        quantity_evidence_status="VERIFIED" if held is not None else "UNVERIFIED",
        held_quantity=held, available_quantity=available, broker_unavailable_quantity=unavailable,
    )


class OwnerRecommendation(_StrictModel):
    rank: int = Field(gt=0)
    action: Literal["BUY", "WATCH", "HOLD", "SELL"]
    action_scope: Literal["PAPER_REFERENCE"] = "PAPER_REFERENCE"
    real_account_action: Literal["NOT_ASSESSED"] = "NOT_ASSESSED"
    evidence_status: Literal["VERIFIED", "UNVERIFIED"]
    evidence_reasons: tuple[str, ...] = Field(max_length=12)
    symbol: str = Field(pattern=r"^[A-Z][A-Z0-9.-]{0,14}$")
    rationale: str = Field(min_length=1, max_length=500)
    paper_quantity_reference: str | None
    average_entry: str | None
    entry_trigger: str | None
    maximum_entry: str | None
    initial_stop: str | None
    valid_from: AwareDatetime | None
    expires_at: AwareDatetime | None
    plan_id: uuid.UUID | None
    exit_event_id: uuid.UUID | None
    # Optional so immutable v1 artifacts written before this additive view still parse.
    holding_context: PaperHoldingContext | None = None

    @model_validator(mode="after")
    def _validate_evidence(self) -> OwnerRecommendation:
        if self.holding_context is not None and (
            self.action == "BUY" or self.valid_from is not None or self.expires_at is not None
        ):
            raise ValueError("Held-position references cannot carry an entry deadline or BUY")
        if (self.evidence_status == "VERIFIED") == bool(self.evidence_reasons):
            raise ValueError("evidence status conflicts with reasons")
        if self.evidence_status == "UNVERIFIED" and self.action != "WATCH":
            raise ValueError("unverified recommendation must be WATCH-only")
        if self.action in {"BUY", "HOLD", "SELL"} and (
            self.plan_id is None or self.initial_stop is None
        ):
            raise ValueError("actionable recommendation lacks plan or stop evidence")
        if self.action in {"HOLD", "SELL"} and self.exit_event_id is None:
            raise ValueError("position recommendation lacks exit lifecycle evidence")
        return self


class RecommendationSnapshot(_StrictModel):
    schema_version: Literal["owner-recommendations-v1"]
    real_account_positions_verified: Literal[False] = False
    generated_at: AwareDatetime
    valid_until: AwareDatetime
    checkpoint_id: uuid.UUID | None
    checkpoint_observed_at: AwareDatetime | None
    checkpoint_actual_positions_hash: str | None = Field(
        default=None, pattern=r"^[0-9a-f]{64}$"
    )
    evidence_status: Literal["VERIFIED", "UNVERIFIED"]
    evidence_reasons: tuple[str, ...] = Field(max_length=12)
    open_paper_positions: int = Field(ge=0)
    nonterminal_current_session_plans: int = Field(ge=0)
    capacity_skipped_setups: int = Field(ge=0)
    ranking_rule: Literal[
        "SELL_THEN_BUY_THEN_HOLD_THEN_WATCH;STRATEGY_PRIORITY;SYMBOL"
    ]
    real_account_execution: Literal["MANUAL_ONLY"]
    real_account_sizing: Literal["REFERENCE_ONLY"]
    items: tuple[OwnerRecommendation, ...] = Field(max_length=128)

    @model_validator(mode="after")
    def _validate_snapshot(self) -> RecommendationSnapshot:
        provenance = (
            self.checkpoint_id,
            self.checkpoint_observed_at,
            self.checkpoint_actual_positions_hash,
        )
        if any(value is None for value in provenance) and any(
            value is not None for value in provenance
        ):
            raise ValueError("checkpoint provenance is incomplete")
        if self.checkpoint_observed_at is not None and (
            self.valid_until
            != self.checkpoint_observed_at + RECOMMENDATION_SNAPSHOT_MAX_AGE
        ):
            raise ValueError("checkpoint validity window is inconsistent")
        if self.checkpoint_observed_at is None and self.valid_until != self.generated_at:
            raise ValueError("checkpoint-free validity window is inconsistent")
        if (self.evidence_status == "VERIFIED") == bool(self.evidence_reasons):
            raise ValueError("snapshot evidence status conflicts with reasons")
        if self.evidence_status == "VERIFIED" and self.checkpoint_id is None:
            raise ValueError("verified snapshot lacks checkpoint provenance")
        if self.evidence_status == "UNVERIFIED" and any(
            item.evidence_status != "UNVERIFIED" or item.action != "WATCH"
            for item in self.items
        ):
            raise ValueError("unverified snapshot must be WATCH-only")
        if any(
            item.action == "BUY"
            and (
                item.valid_from is None
                or item.expires_at is None
                or item.valid_from > self.generated_at
                or item.expires_at <= self.generated_at
            )
            for item in self.items
        ):
            raise ValueError("buy recommendation is outside its activation window")
        if [item.rank for item in self.items] != list(range(1, len(self.items) + 1)):
            raise ValueError("recommendation ranks are not contiguous")
        if len({item.symbol for item in self.items}) != len(self.items):
            raise ValueError("recommendation symbols are not unique")
        if (
            self.open_paper_positions
            + self.nonterminal_current_session_plans
            + self.capacity_skipped_setups
            != len(self.items)
        ):
            raise ValueError("recommendation completeness counts are inconsistent")
        return self

    def as_json_value(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


class CandidateStatusCounts(_StrictModel):
    ACCEPTED: int = Field(ge=0, le=1_000_000)
    CAPACITY_SKIPPED: int = Field(ge=0, le=1_000_000)
    QUARANTINED: int = Field(ge=0, le=1_000_000)
    REJECTED: int = Field(ge=0, le=1_000_000)


class DailyNotificationFacts(_StrictModel):
    """Bounded deterministic counts safe to show when advice is unavailable."""

    schema_version: Literal["daily-notification-facts-v1"]
    signal_session: date
    strategy_id: str = Field(min_length=1, max_length=128)
    strategy_version: str = Field(min_length=1, max_length=64)
    evaluations: int = Field(ge=0, le=1_000_000)
    candidate_status_counts: CandidateStatusCounts
    plans: int = Field(ge=0, le=1_000_000)
    entries: int = Field(ge=0, le=1_000_000)
    fills: int = Field(ge=0, le=1_000_000)
    closed_trades: int = Field(ge=0, le=1_000_000)
    open_paper_positions: int = Field(ge=0, le=1_000_000)
    sample_sufficient_for_strategy_change: bool

    @model_validator(mode="after")
    def _validate_counts(self) -> DailyNotificationFacts:
        statuses = self.candidate_status_counts
        if self.evaluations != (
            statuses.ACCEPTED
            + statuses.CAPACITY_SKIPPED
            + statuses.QUARANTINED
            + statuses.REJECTED
        ):
            raise ValueError("notification candidate counts are inconsistent")
        return self

    def as_json_value(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


def parse_recommendation_snapshot(value: object) -> RecommendationSnapshot:
    try:
        return RecommendationSnapshot.model_validate_json(
            json.dumps(value), strict=True
        )
    except (TypeError, ValueError) as error:
        raise RecommendationContractError(
            "Owner recommendation snapshot is invalid."
        ) from error


def parse_daily_notification_facts(value: object) -> DailyNotificationFacts:
    try:
        return DailyNotificationFacts.model_validate_json(
            json.dumps(value), strict=True
        )
    except (TypeError, ValueError) as error:
        raise RecommendationContractError(
            "Daily notification facts are invalid."
        ) from error


def canonical_positions_hash(value: object) -> str:
    """Hash normalized broker actual_positions content, not observation identity."""
    if not isinstance(value, Mapping):
        raise RecommendationContractError("Checkpoint actual positions are invalid.")
    normalized: dict[str, str] = {}
    for raw_key, raw_quantity in value.items():
        try:
            key = str(uuid.UUID(str(raw_key).strip()))
            quantity = Decimal(str(raw_quantity))
        except (InvalidOperation, ValueError, AttributeError) as error:
            raise RecommendationContractError(
                "Checkpoint actual position identity or quantity is invalid."
            ) from error
        if key in normalized or not quantity.is_finite() or quantity < 0:
            raise RecommendationContractError("Checkpoint actual positions are invalid.")
        normalized[key] = format(quantity.normalize(), "f")
    payload = json.dumps(normalized, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()


def fail_closed_snapshot(
    snapshot: RecommendationSnapshot,
    *,
    reason: str,
) -> RecommendationSnapshot:
    """Return a non-actionable view while preserving immutable provenance."""
    items = tuple(
        OwnerRecommendation.model_validate(
            {
                **item.model_dump(),
                "action": "WATCH",
                "evidence_status": "UNVERIFIED",
                "evidence_reasons": _append_reason(item.evidence_reasons, reason),
                "rationale": (
                    "Recommendation evidence is stale or its Paper lifecycle changed; "
                    "take no real-account action until a fresh reconciliation."
                ),
                "holding_context": _unverified_holding_context(item.holding_context),
            },
            strict=True,
        )
        for item in snapshot.items
    )
    return RecommendationSnapshot.model_validate(
        {
            **snapshot.model_dump(
                exclude={"items", "evidence_status", "evidence_reasons"}
            ),
            "evidence_status": "UNVERIFIED",
            "evidence_reasons": _append_reason(snapshot.evidence_reasons, reason),
            "items": items,
        },
        strict=True,
    )


def _unverified_holding_context(context: PaperHoldingContext | None) -> PaperHoldingContext | None:
    if context is None:
        return None
    return PaperHoldingContext(
        exit_phase=context.exit_phase, observed_at=context.observed_at,
        quantity_evidence_status="UNVERIFIED", held_quantity=None,
        available_quantity=None, broker_unavailable_quantity=None,
    )


def _append_reason(reasons: tuple[str, ...], reason: str) -> tuple[str, ...]:
    values = tuple(dict.fromkeys((*reasons, reason)))
    return values if len(values) <= 12 else (*values[:11], reason)


def effective_recommendation_snapshot(
    snapshot: RecommendationSnapshot,
    *,
    now: datetime,
    current_state_verified: bool | None,
) -> RecommendationSnapshot:
    """Apply current-state evidence; successful refresh may supersede old expiry."""
    observed_at = now.astimezone(UTC)
    if current_state_verified is True:
        if observed_at >= snapshot.valid_until.astimezone(UTC):
            # A refreshed lifecycle/position-set check does not refresh old broker
            # available quantities or establish why those shares were unavailable.
            return snapshot.model_copy(update={"items": tuple(
                item.model_copy(update={"holding_context": _unverified_holding_context(
                    item.holding_context,
                )}) for item in snapshot.items
            )})
        return snapshot
    if current_state_verified is False:
        return fail_closed_snapshot(snapshot, reason="CURRENT_EVIDENCE_NOT_VERIFIED")
    if observed_at >= snapshot.valid_until.astimezone(UTC):
        return fail_closed_snapshot(snapshot, reason="SNAPSHOT_VALIDITY_EXPIRED")
    return snapshot


def recommendation_snapshot_is_current(
    session: Session,
    snapshot: RecommendationSnapshot,
    *,
    now: datetime,
) -> bool:
    """Set-wise verify latest Paper positions and all actionable plan lifecycles."""
    observed_at = now.astimezone(UTC)
    checkpoint = session.execute(
        text(
            """
            SELECT checkpoint.id, checkpoint.status, checkpoint.broker,
                   checkpoint.broker_observed_at, checkpoint.actual_positions,
                   snapshot.is_complete AS position_snapshot_complete,
                   snapshot.broker AS position_snapshot_broker,
                   snapshot.broker_observed_at AS position_snapshot_observed_at
            FROM paper_broker_checkpoints checkpoint
            JOIN portfolios portfolio ON portfolio.id = checkpoint.portfolio_id
            JOIN paper_position_snapshots snapshot
              ON snapshot.id = checkpoint.position_snapshot_id
             AND snapshot.portfolio_id = checkpoint.portfolio_id
            WHERE portfolio.portfolio_key = 'CHAMPION_PAPER'
            ORDER BY checkpoint.broker_observed_at DESC, checkpoint.id DESC
            LIMIT 1
            """
        )
    ).mappings().one_or_none()
    if checkpoint is None:
        return False
    checkpoint_at = checkpoint["broker_observed_at"]
    try:
        current_positions_hash = canonical_positions_hash(
            checkpoint["actual_positions"]
        )
    except RecommendationContractError:
        return False
    if (
        not isinstance(checkpoint_at, datetime)
        or checkpoint_at > observed_at
        or checkpoint_at + RECOMMENDATION_SNAPSHOT_MAX_AGE <= observed_at
        or checkpoint["status"] != "CLEAR"
        or checkpoint["broker"] != "ALPACA_PAPER"
        or checkpoint["position_snapshot_complete"] is not True
        or checkpoint["position_snapshot_broker"] != "ALPACA_PAPER"
        or checkpoint["position_snapshot_observed_at"] != checkpoint_at
        or snapshot.checkpoint_actual_positions_hash is None
        or current_positions_hash != snapshot.checkpoint_actual_positions_hash
    ):
        return False
    if observed_at >= snapshot.valid_until.astimezone(UTC) and any(
        item.plan_id is None for item in snapshot.items
    ):
        # Plan-free WATCH facts (for example, capacity-skipped candidates) are
        # immutable selection-time observations.  Broker truth has no lifecycle
        # identity with which to refresh them.
        return False
    plan_items = [
        item
        for item in snapshot.items
        if item.plan_id is not None and item.evidence_status == "VERIFIED"
    ]
    if any(
        item.plan_id is not None and item.evidence_status != "VERIFIED"
        for item in snapshot.items
    ):
        return False
    if not plan_items:
        # A fresh broker checkpoint can confirm positions, but it cannot refresh an
        # old capacity-skipped/watch-only candidate decision.  Those facts have no
        # plan lifecycle to revalidate, so the immutable snapshot window remains
        # their upper bound.
        return observed_at < snapshot.valid_until.astimezone(UTC)
    plan_ids = json.dumps([str(item.plan_id) for item in plan_items])
    rows = session.execute(
        text(
            """
            SELECT plan.id, plan.state, plan.quantity, plan.entry_trigger,
                   plan.maximum_entry, plan.initial_stop, plan.valid_from,
                   plan.expires_at,
                   EXISTS (
                     SELECT 1 FROM order_intents intent
                     WHERE intent.trade_plan_id = plan.id
                       AND intent.purpose = 'ENTRY'
                   ) AS has_entry_intent,
                   exit_event.id AS exit_event_id,
                   exit_event.phase AS exit_phase,
                   exit_event.discrepancy_codes AS exit_discrepancy_codes
            FROM trade_plans plan
            LEFT JOIN LATERAL (
              SELECT event.id, event.phase, event.discrepancy_codes
              FROM paper_exit_events event
              WHERE event.trade_plan_id = plan.id
              ORDER BY event.event_version DESC, event.id DESC
              LIMIT 1
            ) exit_event ON true
            WHERE plan.id IN (
              SELECT CAST(value AS uuid)
              FROM jsonb_array_elements_text(CAST(:plan_ids AS jsonb)) AS value
            )
            """
        ),
        {"plan_ids": plan_ids},
    ).mappings().all()
    by_id = {str(row["id"]): dict(row) for row in rows}
    if len(by_id) != len(plan_items):
        return False
    return all(
        _plan_item_is_current(item, by_id[str(item.plan_id)], now=observed_at)
        for item in plan_items
    )


def _plan_item_is_current(
    item: OwnerRecommendation,
    row: Mapping[str, Any],
    *,
    now: datetime,
) -> bool:
    if row["initial_stop"] is None or not _decimal_equal(
        item.initial_stop, row["initial_stop"]
    ):
        return False
    if item.action == "BUY":
        return (
            row["state"] == "PUBLISHED_NO_SUBMISSION"
            and row["has_entry_intent"] is False
            and _decimal_equal(item.paper_quantity_reference, row["quantity"])
            and _decimal_equal(item.entry_trigger, row["entry_trigger"])
            and _decimal_equal(item.maximum_entry, row["maximum_entry"])
            and _timestamp_equal(item.valid_from, row["valid_from"])
            and _timestamp_equal(item.expires_at, row["expires_at"])
            and isinstance(row["valid_from"], datetime)
            and row["valid_from"] <= now
            and isinstance(row["expires_at"], datetime)
            and row["expires_at"] > now
        )
    if item.action == "WATCH":
        return (
            item.exit_event_id is None
            and row["state"]
            in {
                "PUBLISHED_NO_SUBMISSION",
                "ACTIVE",
                "SUBMITTING",
                "ACKNOWLEDGED",
                "PARTIALLY_FILLED",
                "FILLED",
                "PROTECTED",
            }
            and (
                row["has_entry_intent"] is False
                if row["state"] == "PUBLISHED_NO_SUBMISSION"
                else row["has_entry_intent"] is True
            )
            and _decimal_equal(item.paper_quantity_reference, row["quantity"])
            and _decimal_equal(item.entry_trigger, row["entry_trigger"])
            and _decimal_equal(item.maximum_entry, row["maximum_entry"])
            and _timestamp_equal(item.valid_from, row["valid_from"])
            and _timestamp_equal(item.expires_at, row["expires_at"])
            and isinstance(row["expires_at"], datetime)
            and row["expires_at"] > now
        )
    if str(row["exit_event_id"]) != str(item.exit_event_id):
        return False
    if row["exit_discrepancy_codes"]:
        return False
    expected_phases = (
        {"FULL_EXIT_PENDING", "PROTECTIVE_EXIT_PENDING"}
        if item.action == "SELL"
        else {
            "INITIAL_PROTECTION",
            "FIRST_REDUCTION_PENDING",
            "RUNNER",
            "RUNNER_STOP_PENDING",
        }
    )
    return row["exit_phase"] in expected_phases and row["state"] not in {
        "CLOSED",
        "CANCELED",
        "EXPIRED",
    }


def _decimal_equal(left: str | None, right: object) -> bool:
    if left is None or right is None:
        return left is None and right is None
    try:
        return Decimal(left) == Decimal(str(right))
    except InvalidOperation:
        return False


def _timestamp_equal(left: datetime | None, right: object) -> bool:
    return (
        left is not None
        and isinstance(right, datetime)
        and left.astimezone(UTC) == right.astimezone(UTC)
    )
