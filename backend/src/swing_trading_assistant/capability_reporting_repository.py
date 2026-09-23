"""Read-only final contradiction check for reporting, never execution authority."""

from datetime import datetime, timedelta
from decimal import Decimal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from swing_trading_assistant import execution_diagnostics as diagnostics
from swing_trading_assistant.exit_capabilities import ProtectionObservation
from swing_trading_assistant.paper_exit_observation import PostgresEmergencyExitStateSource
from swing_trading_assistant.persistence.paper_execution import (
    _known_open_orders_from_session,
    canonical_hash,
)
from swing_trading_assistant.persistence.paper_exit import PostgresPaperExitJournal


class PostgresProtectionReportingVerifier:
    def __init__(self, factory: sessionmaker[Session]) -> None:
        self.factory = factory

    def verify(
        self, observations: tuple[ProtectionObservation, ...], *, checkpoint_id: UUID,
        checkpoint_hash: str, now: datetime,
    ) -> bool:
        if not observations or len(observations) > 24:
            diagnostics.reporting_rejection("VERIFY_INPUT_INVALID")
            return False
        expected_positions = {item.report.symbol: Decimal(item.quantity) for item in observations}
        if len(expected_positions) != len(observations):
            diagnostics.reporting_rejection("VERIFY_INPUT_INVALID")
            return False
        with self.factory.begin() as session:
            session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
            row = session.execute(text("""
                SELECT checkpoint.*, snapshot.is_complete AS positions_complete,
                       snapshot.content_hash AS position_hash,
                       snapshot.broker_observed_at AS position_observed_at
                FROM paper_broker_checkpoints checkpoint
                JOIN portfolios p ON p.id=checkpoint.portfolio_id
                JOIN paper_position_snapshots snapshot
                  ON snapshot.id=checkpoint.position_snapshot_id
                 AND snapshot.portfolio_id=checkpoint.portfolio_id
                WHERE p.portfolio_key='CHAMPION_PAPER'
                ORDER BY checkpoint.recorded_at DESC, checkpoint.id DESC LIMIT 1
            """)).mappings().one_or_none()
            if row is None or (
                row["id"] != checkpoint_id or row["checkpoint_hash"] != checkpoint_hash
                or row["status"] != "CLEAR" or not row["positions_complete"]
                or row["broker"] != "ALPACA_PAPER"
                or row["position_observed_at"] != row["broker_observed_at"]
                or not timedelta(0) <= now - row["broker_observed_at"] <= timedelta(minutes=2)
            ):
                diagnostics.reporting_rejection("VERIFY_CHECKPOINT_INVALID")
                return False
            positions = session.execute(text("""
                SELECT item.instrument_id, instrument.symbol, item.quantity
                FROM paper_position_snapshot_items item
                JOIN instruments instrument ON instrument.id=item.instrument_id
                WHERE item.snapshot_id=:id
            """), {"id": row["position_snapshot_id"]}).mappings().all()
            actual = {str(item["instrument_id"]): item["quantity"] for item in positions}
            original = row["actual_positions"]
            if (not isinstance(original, dict) or len(actual) != len(positions)
                    or len({item["symbol"] for item in positions}) != len(positions)
                    or set(original) != set(actual)):
                diagnostics.reporting_rejection("VERIFY_POSITION_SHAPE_INVALID")
                return False
            # The writer commits original Decimal strings. Numeric(20,8) rows
            # preserve values but not their textual scale; never re-hash their
            # reformatted strings or normalize an immutable original commitment.
            for instrument_id, quantity in original.items():
                if not isinstance(quantity, str):
                    diagnostics.reporting_rejection("VERIFY_POSITION_VALUE_INVALID")
                    return False
                try:
                    parsed = Decimal(quantity)
                except ArithmeticError:
                    diagnostics.reporting_rejection("VERIFY_POSITION_VALUE_INVALID")
                    return False
                if not parsed.is_finite() or parsed < 0 or parsed != actual[instrument_id]:
                    diagnostics.reporting_rejection("VERIFY_POSITION_VALUE_INVALID")
                    return False
            if canonical_hash({
                "portfolio_id": row["portfolio_id"], "broker": row["broker"],
                "broker_observed_at": row["broker_observed_at"],
                "positions_are_complete": True, "positions": original,
            }) != row["position_hash"]:
                diagnostics.reporting_rejection("VERIFY_POSITION_HASH_INVALID")
                return False
            if {item["symbol"]: item["quantity"] for item in positions
                if item["quantity"] != 0} != expected_positions:
                diagnostics.reporting_rejection("VERIFY_EXPOSURE_MISMATCH")
                return False
            latest_snapshot = session.execute(text("""
                SELECT id FROM paper_position_snapshots WHERE portfolio_id=:portfolio
                ORDER BY ingested_at DESC, id DESC LIMIT 1
            """), {"portfolio": row["portfolio_id"]}).scalar_one()
            if latest_snapshot != row["position_snapshot_id"]:
                diagnostics.reporting_rejection("VERIFY_SNAPSHOT_SUPERSEDED")
                return False
            known = _known_open_orders_from_session(
                session, portfolio_id=row["portfolio_id"], observed_through=now, limit=500,
            )
            expected_orders = tuple(sorted(
                (order for item in observations for order in item.orders),
                key=lambda order: order.client_order_id,
            ))
            if not known.complete or known.identities != expected_orders:
                diagnostics.reporting_rejection("VERIFY_ORDERS_MISMATCH")
                return False
        # Verify lifecycle/emergency again after the portfolio snapshot. No provider
        # requests, no state mutation, and no reuse as a claim/dispatch input.
        journal = PostgresPaperExitJournal(self.factory)
        emergency = PostgresEmergencyExitStateSource(self.factory)
        for item in observations:
            current = journal.get_exit(item.plan_decision_hash)
            if (current is None or current.exit != item.expected_exit
                    or current.transition.commands or current.dispatches):
                diagnostics.reporting_rejection("VERIFY_LIFECYCLE_CHANGED")
                return False
            if emergency.emergency_exit_required(plan=current.plan, now=now) is not False:
                diagnostics.reporting_rejection("VERIFY_EMERGENCY_UNCLEAR", item.report.symbol)
                return False
        return True
