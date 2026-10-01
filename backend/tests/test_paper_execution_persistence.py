import unittest
import uuid
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from swing_trading_assistant.brokers import client_order_id_for
from swing_trading_assistant.execution import CommandKind, ExecutionCommand, new_paper_execution
from swing_trading_assistant.persistence.paper_execution import (
    CLAIM_TRIGGERED_ENTRY_PLAN_SQL,
    EXPIRE_UNSUBMITTED_ENTRY_PLANS_SQL,
    KNOWN_TERMINAL_RECENT_ORDERS_SQL,
    LIST_PENDING_ENTRY_PLANS_SQL,
    OUTSTANDING_DISPATCHES_SQL,
    PORTFOLIO_COMMITMENT_SQL,
    PORTFOLIO_POLICY_BARS_SQL,
    RECOVERABLE_PAPER_WORK_SQL,
    FillObservation,
    KnownTerminalRecentOrders,
    PersistenceConflict,
    PortfolioCommitment,
    PostgresPaperExecutionRepository,
    PreEntryBrokerCheckpointDraft,
    _checkpoint_recent_order_semantics,
    _claimable_plan,
    _hydrate_paper_execution,
    _known_terminal_order_codes,
    _known_terminal_recent_orders_from_rows,
    _outstanding_dispatch,
    _pending_plan,
    _portfolio_policy_evidence_from_row,
    _validate_portfolio_claim,
    canonical_hash,
    entry_client_order_id,
    entry_intent_idempotency_key,
    stable_id,
    validate_circuit_transition,
    validate_intent_transition,
)
from swing_trading_assistant.portfolio_policy import PortfolioPolicyEvidence

NOW = datetime(2026, 9, 2, 16, 0, tzinfo=UTC)


def _policy_evidence(
    symbol: str, *, bucket: str = "core_technology", invert: bool = False
) -> PortfolioPolicyEvidence:
    sessions = tuple(
        (NOW.date() - timedelta(days=90 - index)).isoformat() for index in range(61)
    )
    closes = tuple(
        Decimal(100 + index)
        if not invert
        else Decimal(100 + index) + Decimal(index % 2) * Decimal(5)
        for index in range(61)
    )
    hashes = tuple(f"{index + 1:064x}" for index in range(61))
    return PortfolioPolicyEvidence(symbol, bucket, sessions, closes, hashes)


class PaperExecutionPersistenceContractTest(unittest.TestCase):
    def _claimable_row(self) -> dict[str, object]:
        exit_lifecycle = {
            "initial_protection": "GTC_STOP_MARKET_AFTER_EACH_CONFIRMED_FILL",
            "initial_stop": "94.50",
            "pullback_low": "95.00",
            "first_target_r_multiple": "1.50",
            "first_reduction_fraction": "0.50_FLOOR",
            "runner_floor": "ACTUAL_ENTRY",
            "runner_trailing_atr_multiple": "2.00",
            "fixed_atr14": "2.00",
            "time_exit_holding_day": 10,
            "after_hours_disabled": True,
        }
        decision = {
            "strategy_id": "champion_trend_pullback",
            "strategy_version": "1.0.0",
            "portfolio_policy_version": "champion-paper-research-12-v1",
            "portfolio": "CHAMPION_PAPER",
            "symbol": "TEST",
            "side": "BUY_LONG",
            "effective_regime": "GREEN",
            "portfolio_equity": "20000",
            "settled_unreserved_cash": "20000",
            "risk_budget": "50.00",
            "notional_cap": "2000.00",
            "sizing_risk_per_share": "5.60",
            "quantity": 8,
            "entry_order_type": "BOUNDED_MARKETABLE_LIMIT",
            "entry_trigger": "99.01",
            "maximum_entry": "100.00",
            "initial_stop": "94.50",
            "valid_from": NOW.isoformat(),
            "expires_at": datetime(2026, 9, 3, 16, 0, tzinfo=UTC).isoformat(),
            "exit_lifecycle": exit_lifecycle,
            "setup_key": "champion_trend_pullback:1.0.0:TEST:2026-08-31:2026-09-01",
        }
        decision_hash = canonical_hash(decision)
        snapshot = {
            **decision,
            "pullback_low": "95.00",
            "planned_risk": "44.00",
            "maximum_notional": "800.00",
            "decision_hash": decision_hash,
            "state": "PUBLISHED_NO_SUBMISSION",
        }
        return {
            "id": uuid.uuid4(),
            "decision_hash": decision_hash,
            "quantity": 8,
            "entry_trigger": Decimal("99.01"),
            "maximum_entry": Decimal("100.00"),
            "initial_stop": Decimal("94.50"),
            "valid_from": NOW,
            "expires_at": datetime(2026, 9, 3, 16, 0, tzinfo=UTC),
            "published_at": NOW,
            "decision_snapshot": snapshot,
            "symbol": "TEST",
            "checkpoint_id": uuid.uuid4(),
        }

    def _known_terminal_order_row(self) -> dict[str, object]:
        intent_id = uuid.uuid4()
        plan_id = uuid.uuid4()
        attempt_id = uuid.uuid4()
        client_id = "sta-v1-known-terminal"
        broker_id = "broker-known-terminal"
        plan_decision_hash = "d" * 64
        intent_snapshot = {
            "schema_version": "1.0",
            "action": "SUBMIT_BOUNDED_LIMIT_BUY",
            "broker": "ALPACA_PAPER",
            "trade_plan_id": str(plan_id),
            "plan_decision_hash": plan_decision_hash,
            "quantity": 2,
            "entry_trigger": "99",
            "maximum_entry": "100",
            "initial_stop": "94",
            "valid_from": NOW.isoformat(),
            "expires_at": (NOW + timedelta(days=1)).isoformat(),
            "client_order_id": client_id,
            "checkpoint_id": str(uuid.uuid4()),
            "activation_evidence_hash": "a" * 64,
            "known_terminal_recent_orders_snapshot_hash": "b" * 64,
            "recent_order_semantic_snapshot_hash": "c" * 64,
            "known_open_orders_snapshot_hash": "d" * 64,
            "portfolio_commitment_snapshot_hash": "e" * 64,
        }
        intent_hash = canonical_hash(
            {
                "trade_plan_id": plan_id,
                "purpose": "ENTRY",
                "client_order_id": client_id,
                "request_snapshot": intent_snapshot,
            }
        )
        intent_data = {"reason_code": "BROKER_AUTHORITATIVE_POSITION_FLAT"}
        intent_event_hash = canonical_hash(
            {
                "intent_id": intent_id,
                "state": "CLOSED",
                "reason_code": "BROKER_AUTHORITATIVE_POSITION_FLAT",
            }
        )
        attempt_snapshot = {
            "kind": "SUBMIT_ENTRY",
            "idempotency_key": f"paper-entry:{plan_decision_hash}",
            "quantity": 2,
            "maximum_limit_price": "100",
            "broker_order_id": None,
            "order_type": "LIMIT",
            "time_in_force": "DAY",
            "order_class": None,
            "protective_stop_price": None,
            "lookup_client_order_id": None,
        }
        client_id = client_order_id_for(str(attempt_snapshot["idempotency_key"]))
        intent_snapshot["client_order_id"] = client_id
        intent_hash = canonical_hash(
            {
                "trade_plan_id": plan_id,
                "purpose": "ENTRY",
                "client_order_id": client_id,
                "request_snapshot": intent_snapshot,
            }
        )
        attempt_data = {
            "outcome": "ACKNOWLEDGED",
            "broker_order_id": broker_id,
            "broker_status": "filled",
        }
        attempt_event_hash = canonical_hash(
            {
                "attempt_id": attempt_id,
                "event_type": "ACKNOWLEDGED",
                "data": attempt_data,
            }
        )
        raw = {
            "broker_order_id": broker_id,
            "client_order_id": client_id,
            "symbol": "TEST",
            "quantity": "2",
            "filled_quantity": "2",
            "side": "buy",
            "order_type": "limit",
            "time_in_force": "day",
            "status": "filled",
            "limit_price": "100",
            "stop_price": None,
            "submitted_at": NOW.isoformat(),
            "filled_at": NOW.isoformat(),
            "canceled_at": None,
        }
        observation_hash = canonical_hash(
            {"intent_id": intent_id, "broker_order_id": broker_id, "snapshot": raw}
        )
        return {
            "portfolio_id": uuid.uuid4(),
            "environment": "PAPER",
            "broker": "ALPACA_PAPER",
            "execution_mode": "JOURNAL_FIRST",
            "order_intent_id": intent_id,
            "trade_plan_id": plan_id,
            "plan_decision_hash": plan_decision_hash,
            "plan_quantity": 2,
            "plan_maximum_entry": Decimal("100"),
            "plan_initial_stop": Decimal("94"),
            "purpose": "ENTRY",
            "client_order_id": client_id,
            "plan_symbol": "TEST",
            "intent_request_hash": intent_hash,
            "intent_request_snapshot": intent_snapshot,
            "created_at": NOW,
            "latest_intent_state": "CLOSED",
            "latest_intent_version": 5,
            "latest_intent_hash": intent_event_hash,
            "latest_intent_reason": "BROKER_AUTHORITATIVE_POSITION_FLAT",
            "latest_intent_data": intent_data,
            "intent_event_count": 5,
            "attempt_id": attempt_id,
            "attempt_number": 1,
            "attempt_client_order_id": client_id,
            "attempt_request_hash": canonical_hash(attempt_snapshot),
            "attempt_request_snapshot": attempt_snapshot,
            "latest_attempt_event": "ACKNOWLEDGED",
            "latest_attempt_sequence": 2,
            "latest_attempt_hash": attempt_event_hash,
            "latest_attempt_data": attempt_data,
            "attempt_event_count": 2,
            "broker_order_id": broker_id,
            "broker_status": "filled",
            "broker_side": "BUY",
            "broker_order_type": "limit",
            "requested_quantity": Decimal("2"),
            "cumulative_filled_quantity": Decimal("2"),
            "limit_price": Decimal("100"),
            "stop_price": None,
            "broker_updated_at": NOW,
            "observed_at": NOW,
            "observation_quality": "CURRENT",
            "content_hash": observation_hash,
            "raw_snapshot": raw,
        }

    def test_claim_hydrates_a_complete_hash_verified_trade_plan(self) -> None:
        claimed = _claimable_plan(self._claimable_row())  # type: ignore[arg-type]
        self.assertEqual(claimed.paper_trade_plan.symbol, "TEST")
        self.assertEqual(claimed.paper_trade_plan.pullback_low, Decimal("95.00"))
        self.assertEqual(claimed.paper_trade_plan.setup_key.split(":")[2], "TEST")
        self.assertEqual(claimed.paper_trade_plan.decision_hash, claimed.decision_hash)

    def test_pending_read_hydrates_full_plan_without_checkpoint(self) -> None:
        row = self._claimable_row()
        row.pop("checkpoint_id")
        pending = _pending_plan(row)  # type: ignore[arg-type]
        self.assertEqual(pending.trade_plan_id, row["id"])
        self.assertEqual(pending.plan.symbol, "TEST")
        self.assertEqual(pending.plan.decision_hash, pending.decision_hash)

    def test_claim_rejects_a_corrupt_or_incomplete_plan_snapshot(self) -> None:
        row = deepcopy(self._claimable_row())
        snapshot = row["decision_snapshot"]
        assert isinstance(snapshot, dict)
        snapshot["pullback_low"] = "96.00"
        with self.assertRaisesRegex(RuntimeError, "snapshot is invalid"):
            _claimable_plan(row)  # type: ignore[arg-type]

    def test_canonical_hash_and_ids_are_deterministic(self) -> None:
        first = canonical_hash({"quantity": Decimal("2.00"), "symbol": "TEST"})
        second = canonical_hash({"symbol": "TEST", "quantity": Decimal("2.00")})
        self.assertEqual(first, second)
        self.assertEqual(stable_id("same-key"), stable_id("same-key"))
        self.assertNotEqual(stable_id("same-key"), stable_id("different-key"))

    def test_entry_identity_is_derived_only_from_the_plan_decision_hash(self) -> None:
        decision_hash = "a" * 64
        self.assertEqual(
            entry_intent_idempotency_key(decision_hash),
            f"paper-entry:{decision_hash}",
        )
        self.assertEqual(
            entry_client_order_id(decision_hash),
            client_order_id_for(entry_intent_idempotency_key(decision_hash)),
        )
        self.assertLessEqual(len(entry_client_order_id(decision_hash)), 48)
        with self.assertRaisesRegex(ValueError, "64 lowercase hexadecimal"):
            entry_intent_idempotency_key("not-a-decision-hash")

    def test_triggered_claim_sql_is_atomic_and_fail_closed(self) -> None:
        self.assertIn("plan.portfolio = 'CHAMPION_PAPER'", CLAIM_TRIGGERED_ENTRY_PLAN_SQL)
        self.assertIn("plan.expires_at > :now", CLAIM_TRIGGERED_ENTRY_PLAN_SQL)
        self.assertIn("intent.purpose = 'ENTRY'", CLAIM_TRIGGERED_ENTRY_PLAN_SQL)
        self.assertIn("checkpoint.status = 'CLEAR'", CLAIM_TRIGGERED_ENTRY_PLAN_SQL)
        self.assertIn("snapshot.is_complete = true", CLAIM_TRIGGERED_ENTRY_PLAN_SQL)
        self.assertIn(":reconciliation_fresh_after", CLAIM_TRIGGERED_ENTRY_PLAN_SQL)
        self.assertIn("paper_account_observations", CLAIM_TRIGGERED_ENTRY_PLAN_SQL)
        self.assertIn("account.is_complete = true", CLAIM_TRIGGERED_ENTRY_PLAN_SQL)
        self.assertIn("account.trading_blocked = false", CLAIM_TRIGGERED_ENTRY_PLAN_SQL)
        self.assertIn("account.cash >= plan.maximum_notional", CLAIM_TRIGGERED_ENTRY_PLAN_SQL)
        self.assertIn(
            "account.non_marginable_buying_power >= plan.maximum_notional",
            CLAIM_TRIGGERED_ENTRY_PLAN_SQL,
        )
        self.assertIn(
            "checkpoint.known_terminal_recent_orders_complete = true",
            CLAIM_TRIGGERED_ENTRY_PLAN_SQL,
        )
        self.assertIn(
            "checkpoint.known_terminal_recent_orders_snapshot_hash IS NOT NULL",
            CLAIM_TRIGGERED_ENTRY_PLAN_SQL,
        )
        self.assertIn(
            "checkpoint.recent_order_semantic_snapshot_hash IS NOT NULL",
            CLAIM_TRIGGERED_ENTRY_PLAN_SQL,
        )
        self.assertIn(
            "breaker.state IN ('OPEN', 'HALF_OPEN')", CLAIM_TRIGGERED_ENTRY_PLAN_SQL
        )
        self.assertIn("FOR UPDATE OF plan", CLAIM_TRIGGERED_ENTRY_PLAN_SQL)

    def test_triggered_claim_consumes_one_exact_correlated_checkpoint(self) -> None:
        self.assertIn("checkpoint.id = :checkpoint_id", CLAIM_TRIGGERED_ENTRY_PLAN_SQL)
        self.assertIn(
            "checkpoint.known_terminal_recent_orders_snapshot_hash "
            "= :known_terminal_recent_orders_snapshot_hash",
            CLAIM_TRIGGERED_ENTRY_PLAN_SQL,
        )
        self.assertIn(
            "checkpoint.recent_order_semantic_snapshot_hash "
            "= :recent_order_semantic_snapshot_hash",
            CLAIM_TRIGGERED_ENTRY_PLAN_SQL,
        )
        self.assertIn(
            "account.broker_observed_at = checkpoint.broker_observed_at",
            CLAIM_TRIGGERED_ENTRY_PLAN_SQL,
        )
        self.assertIn(
            "snapshot.broker_observed_at = checkpoint.broker_observed_at",
            CLAIM_TRIGGERED_ENTRY_PLAN_SQL,
        )
        self.assertIn("account.cash >= plan.maximum_notional", CLAIM_TRIGGERED_ENTRY_PLAN_SQL)
        self.assertIn(
            "account.non_marginable_buying_power >= plan.maximum_notional",
            CLAIM_TRIGGERED_ENTRY_PLAN_SQL,
        )

    def test_ps_026_claim_recomputes_exact_current_broker_snapshot_hash(self) -> None:
        snapshot = [
            {
                "broker_order_id": "broker-entry",
                "client_order_id": "sta-v1-entry",
                "symbol": "AAPL",
                "quantity": "1",
                "filled_quantity": "1",
                "side": "buy",
                "order_type": "limit",
                "time_in_force": "day",
                "status": "filled",
                "limit_price": "100",
                "stop_price": None,
            }
        ]
        digest = canonical_hash(
            {
                "broker": "ALPACA_PAPER",
                "broker_observed_at": NOW,
                "orders": tuple(snapshot),
            }
        )
        row: dict[str, object] = {
            "checkpoint_broker": "ALPACA_PAPER",
            "checkpoint_broker_observed_at": NOW,
            "recent_order_semantic_snapshot": snapshot,
            "recent_order_semantic_snapshot_hash": digest,
        }

        self.assertIsNotNone(_checkpoint_recent_order_semantics(row, digest))
        changed = deepcopy(row)
        changed_snapshot = deepcopy(snapshot)
        changed_snapshot[0].update(
            symbol="EVIL",
            quantity="999",
            filled_quantity="999",
            side="sell",
            order_type="market",
            limit_price=None,
        )
        changed["recent_order_semantic_snapshot"] = changed_snapshot
        self.assertIsNone(_checkpoint_recent_order_semantics(changed, digest))

    def test_pending_plan_read_applies_only_pre_checkpoint_safety(self) -> None:
        self.assertIn("plan.state = 'PUBLISHED_NO_SUBMISSION'", LIST_PENDING_ENTRY_PLANS_SQL)
        self.assertIn("plan.valid_from <= :now", LIST_PENDING_ENTRY_PLANS_SQL)
        self.assertIn("plan.expires_at > :now", LIST_PENDING_ENTRY_PLANS_SQL)
        self.assertIn("intent.purpose = 'ENTRY'", LIST_PENDING_ENTRY_PLANS_SQL)
        self.assertNotIn("competing.state IN", LIST_PENDING_ENTRY_PLANS_SQL)
        self.assertIn("breaker.state IN ('OPEN', 'HALF_OPEN')", LIST_PENDING_ENTRY_PLANS_SQL)
        self.assertNotIn("paper_broker_checkpoints", LIST_PENDING_ENTRY_PLANS_SQL)
        self.assertNotIn("paper_account_observations", LIST_PENDING_ENTRY_PLANS_SQL)
        self.assertNotIn("FOR UPDATE", LIST_PENDING_ENTRY_PLANS_SQL)

    def test_atomic_portfolio_claim_accepts_capacity_and_rejects_policy_conflicts(self) -> None:
        row = self._claimable_row()
        row.update(
            {
                "signal_session": datetime(2026, 9, 1, tzinfo=UTC).date(),
                "checkpoint_equity": Decimal("20000"),
                "checkpoint_cash": Decimal("20000"),
                "checkpoint_buying_power": Decimal("20000"),
            }
        )
        plan = _claimable_plan(row).paper_trade_plan
        empty = PortfolioCommitment(
            portfolio_id=uuid.uuid4(),
            positions={},
            active_plan_count=0,
            decision_hashes=(),
            symbols=(),
            signal_sessions=(),
            planned_risk=Decimal("0"),
            maximum_notional=Decimal("0"),
            complete=True,
            snapshot_hash="a" * 64,
        )

        _validate_portfolio_claim(
            row,
            plan,
            empty,
            candidate_policy_evidence=_policy_evidence(plan.symbol),
        )

        prior_session = PortfolioCommitment(
            portfolio_id=empty.portfolio_id,
            positions={},
            active_plan_count=1,
            decision_hashes=("d" * 64,),
            symbols=("OTHER",),
            signal_sessions=("2026-08-31",),
            planned_risk=Decimal("44"),
            maximum_notional=Decimal("800"),
            complete=True,
            snapshot_hash="e" * 64,
            policy_evidence=(_policy_evidence("OTHER", invert=True),),
        )
        _validate_portfolio_claim(
            row,
            plan,
            prior_session,
            candidate_policy_evidence=_policy_evidence(plan.symbol),
        )

        conflicting = (
            PortfolioCommitment(
                portfolio_id=empty.portfolio_id,
                positions={},
                active_plan_count=1,
                decision_hashes=("b" * 64,),
                symbols=(plan.symbol,),
                signal_sessions=("2026-09-01",),
                planned_risk=Decimal("44"),
                maximum_notional=Decimal("800"),
                complete=True,
                snapshot_hash="c" * 64,
                policy_evidence=(_policy_evidence(plan.symbol, invert=True),),
            ),
        )
        for commitment in conflicting:
            with self.subTest(commitment=commitment.symbols), self.assertRaises(
                PersistenceConflict
            ):
                _validate_portfolio_claim(
                    row,
                    plan,
                    commitment,
                    candidate_policy_evidence=_policy_evidence(plan.symbol),
                )

    def test_atomic_portfolio_claim_enforces_cross_session_policy(self) -> None:
        row = self._claimable_row()
        row.update(
            {
                "checkpoint_equity": Decimal("20000"),
                "checkpoint_cash": Decimal("20000"),
                "checkpoint_buying_power": Decimal("20000"),
            }
        )
        plan = _claimable_plan(row).paper_trade_plan

        def commitment(evidence: tuple[PortfolioPolicyEvidence, ...]) -> PortfolioCommitment:
            return PortfolioCommitment(
                portfolio_id=uuid.uuid4(),
                positions={},
                active_plan_count=len(evidence),
                decision_hashes=tuple(f"{index + 1:064x}" for index in range(len(evidence))),
                symbols=tuple(item.symbol for item in evidence),
                signal_sessions=tuple("2026-08-31" for _ in evidence),
                planned_risk=Decimal("0"),
                maximum_notional=Decimal("0"),
                complete=True,
                snapshot_hash="f" * 64,
                policy_evidence=evidence,
            )

        cases = (
            (
                tuple(_policy_evidence(f"B{index}", invert=True) for index in range(5)),
                _policy_evidence(plan.symbol),
            ),
            (
                (
                    _policy_evidence("QQQ", bucket="technology_etf", invert=True),
                    _policy_evidence("XLK", bucket="technology_etf", invert=True),
                ),
                _policy_evidence(plan.symbol, bucket="technology_etf"),
            ),
            ((_policy_evidence("CORR"),), _policy_evidence(plan.symbol)),
        )
        for existing, candidate in cases:
            with self.subTest(existing=tuple(item.symbol for item in existing)), self.assertRaises(
                PersistenceConflict
            ):
                _validate_portfolio_claim(
                    row,
                    plan,
                    commitment(existing),
                    candidate_policy_evidence=candidate,
                )

    def test_portfolio_policy_evidence_verifies_immutable_bucket_and_61_bars(self) -> None:
        plan = _claimable_plan(self._claimable_row()).paper_trade_plan
        original = _policy_evidence(plan.symbol)
        expected = PortfolioPolicyEvidence(
            symbol=original.symbol,
            bucket=original.bucket,
            sessions=original.sessions,
            closes=(*original.closes[:-1], Decimal("777")),
            bar_content_hashes=(*original.bar_content_hashes[:-1], "f" * 64),
        )
        snapshot = {
            "status": "ACCEPTED",
            "candidate": {"signal_session": "2026-09-01"},
            "portfolio_selection": {"selected": True, "bucket": expected.bucket},
            "features": {"universe": {"bucket": expected.bucket}},
            "bar_content_hashes": list(expected.bar_content_hashes),
        }
        snapshot_hash = canonical_hash(snapshot)
        row = {
            "signal_decision_snapshot": snapshot,
            "signal_decision_hash": snapshot_hash,
            "evaluation_status": "ACCEPTED",
            "evaluation_decision_hash": snapshot_hash,
            "evaluation_decision_snapshot": snapshot,
            "signal_setup_key": plan.setup_key,
            "signal_session": datetime(2026, 9, 1, tzinfo=UTC).date(),
            "instrument_id": uuid.uuid4(),
        }
        bar_rows = tuple(
            {
                "session_date": session,
                "close": close,
                "raw_content_hash": content_hash,
            }
            for session, close, content_hash in zip(
                expected.sessions,
                expected.closes,
                expected.bar_content_hashes,
                strict=True,
            )
        )

        class _Rows:
            def mappings(self) -> "_Rows":
                return self

            def all(self) -> tuple[dict[str, object], ...]:
                return bar_rows

        class _Session:
            def execute(self, statement: object, parameters: object) -> _Rows:
                self.statement = str(statement)
                self.parameters = parameters
                return _Rows()

        session = _Session()
        actual = _portfolio_policy_evidence_from_row(session, row=row, plan=plan)  # type: ignore[arg-type]
        self.assertEqual(actual, expected)
        self.assertEqual(actual.closes[-1], Decimal("777"))
        self.assertEqual(actual.bar_content_hashes[-1], "f" * 64)
        self.assertIn("UNION ALL", session.statement)
        self.assertIn("FROM daily_bar_revisions revision", session.statement)
        self.assertIn("ANY(CAST(:bar_hashes AS text[]))", session.statement)
        self.assertEqual(session.parameters["signal_session"], row["signal_session"])
        self.assertEqual(session.parameters["bar_hashes"], list(expected.bar_content_hashes))
        # Match PostgreSQL's explicit ascending order, and reject reversed evidence.
        self.assertIn(
            "ORDER BY available.session_date, available.raw_content_hash", session.statement
        )
        bar_rows = tuple(reversed(bar_rows))
        with self.assertRaisesRegex(PersistenceConflict, "daily-bar lineage"):
            _portfolio_policy_evidence_from_row(session, row=row, plan=plan)  # type: ignore[arg-type]

        corrupted = dict(row)
        corrupted["signal_decision_hash"] = "a" * 64
        with self.assertRaises(PersistenceConflict):
            _portfolio_policy_evidence_from_row(  # type: ignore[arg-type]
                session, row=corrupted, plan=plan
            )

    def test_repository_exposes_read_only_pending_plan_boundary(self) -> None:
        self.assertIn("list_pending_entry_plans", dir(PostgresPaperExecutionRepository))

    def test_pending_plan_read_atomically_expires_unsubmitted_stale_plans(self) -> None:
        plan_id = uuid.uuid4()
        expires_at = NOW - timedelta(seconds=1)

        class Result:
            def __init__(self, rows: list[dict[str, object]]) -> None:
                self._rows = rows

            def mappings(self) -> "Result":
                return self

            def all(self) -> list[dict[str, object]]:
                return self._rows

        class Session:
            def __init__(self) -> None:
                self.audit_params: list[dict[str, object]] = []
                self.expiry_calls = 0

            def execute(
                self, statement: object, params: dict[str, object] | None = None
            ) -> Result:
                sql = str(statement)
                if "UPDATE trade_plans plan" in sql and "SET state = 'EXPIRED'" in sql:
                    self.expiry_calls += 1
                    if self.expiry_calls == 1:
                        return Result(
                            [
                                {
                                    "id": plan_id,
                                    "decision_hash": "d" * 64,
                                    "expires_at": expires_at,
                                }
                            ]
                        )
                    return Result([])
                if "INSERT INTO audit_events" in sql:
                    assert params is not None
                    self.audit_params.append(params)
                    return Result([])
                if "SELECT plan.id, plan.decision_hash" in sql:
                    return Result([])
                raise AssertionError(f"Unexpected SQL: {sql}")

        class Transaction:
            def __init__(self, session: Session) -> None:
                self._session = session

            def __enter__(self) -> Session:
                return self._session

            def __exit__(self, *_args: object) -> None:
                return None

        class Factory:
            def __init__(self) -> None:
                self.session = Session()

            def begin(self) -> Transaction:
                return Transaction(self.session)

        factory = Factory()
        repository = PostgresPaperExecutionRepository(factory)  # type: ignore[arg-type]

        self.assertEqual(repository.list_pending_entry_plans(now=NOW), ())
        self.assertEqual(repository.list_pending_entry_plans(now=NOW), ())
        self.assertEqual(factory.session.expiry_calls, 2)
        self.assertEqual(len(factory.session.audit_params), 1)
        audit = factory.session.audit_params[0]
        self.assertEqual(audit["entity_id"], plan_id)
        self.assertEqual(audit["action"], "PAPER_TRADE_PLAN_EXPIRED_UNSUBMITTED")
        self.assertEqual(audit["idempotency_key"], f"paper-plan-natural-expiry:{plan_id}")
        self.assertIn("ENTRY_WINDOW_EXPIRED", str(audit["event_data"]))

    def test_natural_expiry_sql_is_concurrent_safe_and_leaves_owned_plans_alone(self) -> None:
        self.assertIn("plan.state = 'PUBLISHED_NO_SUBMISSION'", EXPIRE_UNSUBMITTED_ENTRY_PLANS_SQL)
        self.assertIn("plan.expires_at <= :expired_at", EXPIRE_UNSUBMITTED_ENTRY_PLANS_SQL)
        self.assertIn("NOT EXISTS", EXPIRE_UNSUBMITTED_ENTRY_PLANS_SQL)
        self.assertIn("intent.purpose = 'ENTRY'", EXPIRE_UNSUBMITTED_ENTRY_PLANS_SQL)
        self.assertIn("RETURNING plan.id", EXPIRE_UNSUBMITTED_ENTRY_PLANS_SQL)

    def test_portfolio_commitment_reads_the_current_slot_policy_plus_overflow(self) -> None:
        # A literal legacy cap (LIMIT 13) silently truncated 14+ ACTIVE plans
        # under the 15-slot policy; the bound is now the current limit + 1.
        self.assertIn("LIMIT :row_limit", PORTFOLIO_COMMITMENT_SQL)
        self.assertNotIn("LIMIT 13", PORTFOLIO_COMMITMENT_SQL)
        self.assertNotIn("LIMIT 4", PORTFOLIO_COMMITMENT_SQL)
        self.assertIn("signal.decision_snapshot", PORTFOLIO_COMMITMENT_SQL)
        self.assertIn("UNION ALL", PORTFOLIO_POLICY_BARS_SQL)
        self.assertIn("ANY(CAST(:bar_hashes AS text[]))", PORTFOLIO_POLICY_BARS_SQL)

    def test_ps_042_repository_exposes_durable_pre_submission_cancellation(self) -> None:
        self.assertIn("cancel_pending_entry_plan", dir(PostgresPaperExecutionRepository))

    def test_known_recent_order_query_is_portfolio_scoped_bounded_and_evidence_based(
        self,
    ) -> None:
        self.assertIn("portfolio.id = :portfolio_id", KNOWN_TERMINAL_RECENT_ORDERS_SQL)
        self.assertIn("candidate.broker = 'ALPACA_PAPER'", KNOWN_TERMINAL_RECENT_ORDERS_SQL)
        self.assertIn("candidate.observed_at >= :observed_after", KNOWN_TERMINAL_RECENT_ORDERS_SQL)
        self.assertIn(
            "candidate.observed_at <= :observed_through",
            KNOWN_TERMINAL_RECENT_ORDERS_SQL,
        )
        self.assertIn("paper_order_attempt_events", KNOWN_TERMINAL_RECENT_ORDERS_SQL)
        self.assertIn("paper_order_observations", KNOWN_TERMINAL_RECENT_ORDERS_SQL)
        self.assertIn("LIMIT :row_limit", KNOWN_TERMINAL_RECENT_ORDERS_SQL)
        self.assertIn("list_known_terminal_recent_orders", dir(PostgresPaperExecutionRepository))

    def test_known_recent_order_snapshot_rejects_incomplete_claims(self) -> None:
        digest = canonical_hash({"scope": "recent"})
        snapshot = KnownTerminalRecentOrders((), True, digest, ())
        self.assertTrue(snapshot.complete)
        with self.assertRaisesRegex(ValueError, "completeness"):
            KnownTerminalRecentOrders((), True, digest, ("HISTORY_INCOMPLETE",))

    def test_known_terminal_order_requires_verified_broker_and_journal_evidence(self) -> None:
        row = self._known_terminal_order_row()
        self.assertEqual(_known_terminal_order_codes(row), ())  # type: ignore[arg-type]
        row["latest_attempt_event"] = "SENT"
        self.assertIn(
            "RECENT_ORDER_BROKER_OUTCOME_UNVERIFIED",
            _known_terminal_order_codes(row),  # type: ignore[arg-type]
        )

    def test_generated_only_client_id_is_not_known_recent_order_evidence(self) -> None:
        row = self._known_terminal_order_row()
        row["attempt_id"] = None
        row["broker_order_id"] = None
        row["raw_snapshot"] = None
        codes = _known_terminal_order_codes(row)  # type: ignore[arg-type]
        self.assertIn("RECENT_ORDER_ATTEMPT_CORRUPT", codes)
        self.assertIn("RECENT_ORDER_BROKER_OBSERVATION_CORRUPT", codes)

    def test_closed_trade_recent_orders_are_allowlisted_only_with_complete_terminal_evidence(
        self,
    ) -> None:
        def terminal_row(
            purpose: str,
            idempotency_key: str,
            broker_order_id: str,
            *,
            side: str,
            order_type: str,
        ) -> dict[str, object]:
            row = self._known_terminal_order_row()
            if purpose == "ENTRY":
                idempotency_key = f"paper-entry:{row['plan_decision_hash']}"
            client_order_id = client_order_id_for(idempotency_key)
            if purpose in {"ENTRY", "ENSURE_PROTECTIVE_STOP"}:
                attempt_snapshot: dict[str, object] = {
                    "kind": "SUBMIT_ENTRY" if purpose == "ENTRY" else purpose,
                    "idempotency_key": idempotency_key,
                    "quantity": 2,
                    "maximum_limit_price": "100" if purpose == "ENTRY" else None,
                    "broker_order_id": (
                        None if purpose == "ENTRY" else "broker-filled-entry"
                    ),
                    "order_type": "LIMIT" if purpose == "ENTRY" else "STOP_MARKET",
                    "time_in_force": "DAY" if purpose == "ENTRY" else "GTC",
                    "order_class": None,
                    "protective_stop_price": "94" if order_type == "stop" else None,
                    "lookup_client_order_id": None,
                }
                intent_snapshot = (
                    {
                        "schema_version": "1.0",
                        "action": "SUBMIT_BOUNDED_LIMIT_BUY",
                        "broker": "ALPACA_PAPER",
                        "trade_plan_id": str(row["trade_plan_id"]),
                        "plan_decision_hash": row["plan_decision_hash"],
                        "quantity": 2,
                        "entry_trigger": "99",
                        "maximum_entry": "100",
                        "initial_stop": "94",
                        "valid_from": NOW.isoformat(),
                        "expires_at": (NOW + timedelta(days=1)).isoformat(),
                        "client_order_id": client_order_id,
                        "checkpoint_id": str(uuid.uuid4()),
                        "activation_evidence_hash": "a" * 64,
                        "known_terminal_recent_orders_snapshot_hash": "b" * 64,
                        "recent_order_semantic_snapshot_hash": "c" * 64,
                        "known_open_orders_snapshot_hash": "d" * 64,
                        "portfolio_commitment_snapshot_hash": "e" * 64,
                    }
                    if purpose == "ENTRY"
                    else attempt_snapshot
                )
            else:
                request = {
                    "symbol": "TEST",
                    "side": "SELL",
                    "quantity": 2,
                    "order_type": order_type,
                    "time_in_force": "gtc" if order_type == "stop" else "day",
                    "limit_price": None,
                    "stop_price": "94" if order_type == "stop" else None,
                    "idempotency_key": idempotency_key,
                }
                attempt_snapshot = {
                    "action_id": client_order_id,
                    "kind": purpose.removeprefix("EXIT_"),
                    "command_id": f"command:{idempotency_key}",
                    "cancel_identity": None,
                    "request": request,
                }
                intent_snapshot = attempt_snapshot
            row.update(
                purpose=purpose,
                client_order_id=client_order_id,
                attempt_client_order_id=client_order_id,
                intent_request_snapshot=intent_snapshot,
                attempt_request_snapshot=attempt_snapshot,
                attempt_request_hash=canonical_hash(attempt_snapshot),
                broker_order_id=broker_order_id,
                broker_side=side,
                broker_order_type=order_type,
                limit_price=Decimal("100") if order_type == "limit" else None,
                stop_price=Decimal("94") if order_type == "stop" else None,
            )
            row["intent_request_hash"] = canonical_hash(
                {
                    "trade_plan_id": row["trade_plan_id"],
                        "purpose": purpose,
                        "client_order_id": client_order_id,
                        "request_snapshot": intent_snapshot,
                }
            )
            attempt_data = {
                "outcome": "ACKNOWLEDGED",
                "broker_order_id": broker_order_id,
                "broker_status": "filled",
            }
            row["latest_attempt_data"] = attempt_data
            row["latest_attempt_hash"] = canonical_hash(
                {
                    "attempt_id": row["attempt_id"],
                    "event_type": "ACKNOWLEDGED",
                    "data": attempt_data,
                }
            )
            raw = dict(row["raw_snapshot"])  # type: ignore[arg-type]
            raw.update(
                broker_order_id=broker_order_id,
                client_order_id=client_order_id,
                side=side.lower(),
                order_type=order_type,
                time_in_force="gtc" if order_type == "stop" else "day",
                limit_price="100" if order_type == "limit" else None,
                stop_price="94" if order_type == "stop" else None,
            )
            if purpose.startswith("EXIT_SUBMIT_"):
                attempt_data = {
                    "broker": "ALPACA_PAPER",
                    "order": {
                        key: raw[key]
                        for key in (
                            "broker_order_id",
                            "client_order_id",
                            "symbol",
                            "quantity",
                            "filled_quantity",
                            "side",
                            "order_type",
                            "time_in_force",
                            "status",
                            "limit_price",
                            "stop_price",
                        )
                    },
                }
                row["latest_attempt_data"] = attempt_data
                row["latest_attempt_hash"] = canonical_hash(
                    {
                        "attempt_id": row["attempt_id"],
                        "event_type": "ACKNOWLEDGED",
                        "data": attempt_data,
                    }
                )
            row["raw_snapshot"] = raw
            row["content_hash"] = canonical_hash(
                {
                    "intent_id": row["order_intent_id"],
                    "broker_order_id": broker_order_id,
                    "snapshot": raw,
                }
            )
            return row

        portfolio_id = uuid.uuid4()
        rows = [
            terminal_row(
                "ENTRY", "paper-entry:closed", "broker-entry", side="BUY", order_type="limit"
            ),
            terminal_row(
                "ENSURE_PROTECTIVE_STOP",
                "paper-protect:closed",
                "broker-protect",
                side="SELL",
                order_type="stop",
            ),
            terminal_row(
                "EXIT_SUBMIT_MARKET_SELL",
                "paper-exit:closed",
                "broker-exit",
                side="SELL",
                order_type="market",
            ),
        ]
        snapshot = _known_terminal_recent_orders_from_rows(
            portfolio_id=portfolio_id,
            observed_after=datetime(2026, 8, 26, 16, 0, tzinfo=UTC),
            observed_through=NOW,
            limit=500,
            rows=rows,  # type: ignore[arg-type]
        )
        self.assertTrue(snapshot.complete)
        expected_client_ids = tuple(
            sorted(
                client_order_id_for(key)
                for key in (
                    f"paper-entry:{rows[0]['plan_decision_hash']}",
                    "paper-protect:closed",
                    "paper-exit:closed",
                )
            )
        )
        self.assertEqual(snapshot.client_order_ids, expected_client_ids)

        for label, mutate in (
            ("missing", lambda row: row.update(raw_snapshot=None)),
            ("corrupt", lambda row: row.update(content_hash="0" * 64)),
            (
                "nonterminal",
                lambda row: row.update(broker_status="accepted"),
            ),
        ):
            with self.subTest(label=label):
                incomplete_rows = deepcopy(rows)
                mutate(incomplete_rows[1])
                incomplete = _known_terminal_recent_orders_from_rows(
                    portfolio_id=portfolio_id,
                    observed_after=datetime(2026, 8, 26, 16, 0, tzinfo=UTC),
                    observed_through=NOW,
                    limit=500,
                    rows=incomplete_rows,  # type: ignore[arg-type]
                )
                self.assertFalse(incomplete.complete)
                self.assertNotIn(
                    client_order_id_for("paper-protect:closed"),
                    incomplete.client_order_ids,
                )

    def test_ps_023_semantic_and_identity_mismatches_fail_closed(self) -> None:
        request_mismatch = self._known_terminal_order_row()
        changed_request = dict(request_mismatch["attempt_request_snapshot"])  # type: ignore[arg-type]
        changed_request["quantity"] = 3
        request_mismatch["attempt_request_snapshot"] = changed_request
        request_mismatch["attempt_request_hash"] = canonical_hash(changed_request)
        self.assertIn(
            "RECENT_ORDER_REQUEST_SEMANTIC_MISMATCH",
            _known_terminal_order_codes(request_mismatch),  # type: ignore[arg-type]
        )

        outcome_mismatch = self._known_terminal_order_row()
        changed_outcome = {
            "outcome": "ACKNOWLEDGED",
            "broker_order_id": "another-order",
            "broker_status": "filled",
        }
        outcome_mismatch["latest_attempt_data"] = changed_outcome
        outcome_mismatch["latest_attempt_hash"] = canonical_hash(
            {
                "attempt_id": outcome_mismatch["attempt_id"],
                "event_type": "ACKNOWLEDGED",
                "data": changed_outcome,
            }
        )
        self.assertIn(
            "RECENT_ORDER_ATTEMPT_OUTCOME_IDENTITY_MISMATCH",
            _known_terminal_order_codes(outcome_mismatch),  # type: ignore[arg-type]
        )

        for field, value in (
            ("symbol", "WRONG"),
            ("time_in_force", "gtc"),
            ("status", "accepted"),
        ):
            with self.subTest(raw_field=field):
                raw_mismatch = self._known_terminal_order_row()
                changed_raw = dict(raw_mismatch["raw_snapshot"])  # type: ignore[arg-type]
                changed_raw[field] = value
                raw_mismatch["raw_snapshot"] = changed_raw
                raw_mismatch["content_hash"] = canonical_hash(
                    {
                        "intent_id": raw_mismatch["order_intent_id"],
                        "broker_order_id": raw_mismatch["broker_order_id"],
                        "snapshot": changed_raw,
                    }
                )
                self.assertIn(
                    "RECENT_ORDER_BROKER_OBSERVATION_CORRUPT",
                    _known_terminal_order_codes(raw_mismatch),  # type: ignore[arg-type]
                )

    def test_ps_024_snapshot_digest_binds_verified_evidence_not_only_ids(self) -> None:
        portfolio_id = uuid.uuid4()
        original = self._known_terminal_order_row()
        changed_evidence = deepcopy(original)
        changed_evidence["observed_at"] = NOW + timedelta(microseconds=1)
        common = {
            "portfolio_id": portfolio_id,
            "observed_after": NOW - timedelta(days=7),
            "observed_through": NOW + timedelta(seconds=1),
            "limit": 500,
        }
        first = _known_terminal_recent_orders_from_rows(
            **common,
            rows=[original],  # type: ignore[list-item]
        )
        second = _known_terminal_recent_orders_from_rows(
            **common,
            rows=[changed_evidence],  # type: ignore[list-item]
        )
        self.assertTrue(first.complete)
        self.assertTrue(second.complete)
        self.assertEqual(first.client_order_ids, second.client_order_ids)
        self.assertNotEqual(first.snapshot_hash, second.snapshot_hash)

    def test_ps_025_nonterminal_ack_blocks_until_later_terminal_observation(self) -> None:
        portfolio_id = uuid.uuid4()
        nonterminal = self._known_terminal_order_row()
        nonterminal["latest_intent_state"] = "SUBMITTING"
        nonterminal["latest_intent_version"] = 4
        nonterminal["intent_event_count"] = 4
        nonterminal["latest_intent_reason"] = "ATTEMPT_PREPARED"
        nonterminal["latest_intent_data"] = {}
        nonterminal["latest_intent_hash"] = canonical_hash(
            {
                "order_intent_id": nonterminal["order_intent_id"],
                "state": "SUBMITTING",
                "reason_code": "ATTEMPT_PREPARED",
                "data": {},
            }
        )
        attempt_data = {
            "outcome": "ACKNOWLEDGED",
            "broker_order_id": nonterminal["broker_order_id"],
            "broker_status": "accepted",
        }
        nonterminal["latest_attempt_data"] = attempt_data
        nonterminal["latest_attempt_hash"] = canonical_hash(
            {
                "attempt_id": nonterminal["attempt_id"],
                "event_type": "ACKNOWLEDGED",
                "data": attempt_data,
            }
        )
        nonterminal["broker_status"] = "ACCEPTED"
        nonterminal["cumulative_filled_quantity"] = Decimal("0")
        raw = dict(nonterminal["raw_snapshot"])  # type: ignore[arg-type]
        raw.update(status="accepted", filled_quantity="0")
        nonterminal["raw_snapshot"] = raw
        nonterminal["content_hash"] = canonical_hash(
            {
                "intent_id": nonterminal["order_intent_id"],
                "broker_order_id": nonterminal["broker_order_id"],
                "snapshot": raw,
            }
        )
        common = {
            "portfolio_id": portfolio_id,
            "observed_after": NOW - timedelta(days=7),
            "observed_through": NOW + timedelta(seconds=1),
            "limit": 500,
        }
        before = _known_terminal_recent_orders_from_rows(
            **common,
            rows=[nonterminal],  # type: ignore[list-item]
        )
        after = _known_terminal_recent_orders_from_rows(
            **common,
            rows=[self._known_terminal_order_row()],  # type: ignore[list-item]
        )
        self.assertFalse(before.complete)
        self.assertIn("RECENT_ORDER_INTENT_NOT_TERMINAL", before.discrepancy_codes)
        self.assertIn("RECENT_ORDER_BROKER_STATUS_NOT_TERMINAL", before.discrepancy_codes)
        self.assertTrue(after.complete)

    def test_full_recovery_and_lifecycle_queries_are_fail_closed(self) -> None:
        self.assertIn("execution.execution_hash", RECOVERABLE_PAPER_WORK_SQL)
        self.assertIn("execution.execution_snapshot", RECOVERABLE_PAPER_WORK_SQL)
        self.assertIn("plan.state = 'ACTIVE'", RECOVERABLE_PAPER_WORK_SQL)
        self.assertIn(
            "latest_event.event_type IN ('SENT', 'UNKNOWN', 'ERROR')", OUTSTANDING_DISPATCHES_SQL
        )

    def test_recovery_rejects_a_corrupt_execution_snapshot(self) -> None:
        row = self._claimable_row()
        plan = _claimable_plan(row)  # type: ignore[arg-type]
        execution = new_paper_execution(plan.paper_trade_plan)
        snapshot = {
            "setup_key": execution.setup_key,
            "plan_decision_hash": execution.plan_decision_hash,
            "client_order_id": execution.client_order_id,
            "requested_quantity": execution.requested_quantity,
            "state": execution.state.value,
            "submission_requested": execution.submission_requested,
            "broker_order_id": execution.broker_order_id,
            "filled_quantity": execution.filled_quantity,
            "protected_quantity": execution.protected_quantity,
            "cancel_requested": execution.cancel_requested,
            "risk_increase_frozen": execution.risk_increase_frozen,
            "last_broker_observed_at": execution.last_broker_observed_at,
            "last_broker_status": execution.last_broker_status,
            "discrepancy_codes": list(execution.discrepancy_codes),
        }
        stored_hash = canonical_hash(snapshot)
        snapshot["filled_quantity"] = 1
        with self.assertRaisesRegex(RuntimeError, "does not verify"):
            _hydrate_paper_execution(snapshot, stored_hash, plan.paper_trade_plan)

    def test_ps_004_sent_dispatch_recovers_as_lookup_only_for_every_purpose(self) -> None:
        command = ExecutionCommand(
            CommandKind.ENSURE_PROTECTIVE_STOP,
            "protective-stop:key",
            2,
            broker_order_id="entry-order",
            order_type="STOP",
            time_in_force="GTC",
            protective_stop_price=Decimal("94.50"),
        )
        snapshot = {
            "kind": command.kind.value,
            "idempotency_key": command.idempotency_key,
            "quantity": command.quantity,
            "maximum_limit_price": None,
            "broker_order_id": command.broker_order_id,
            "order_type": command.order_type,
            "time_in_force": command.time_in_force,
            "order_class": None,
            "protective_stop_price": command.protective_stop_price,
            "lookup_client_order_id": None,
        }
        row = {
            "dispatch_id": uuid.uuid4(),
            "order_intent_id": uuid.uuid4(),
            "purpose": "PROTECTIVE_STOP",
            "command_kind": command.kind.value,
            "idempotency_key": command.idempotency_key,
            "command_hash": canonical_hash(snapshot),
            "command_snapshot": snapshot,
            "attempt_id": uuid.uuid4(),
            "attempt_number": 1,
            "attempt_client_order_id": client_order_id_for(command.idempotency_key),
            "outbox_state": "PENDING",
            "latest_attempt_event": "SENT",
        }
        recovered = _outstanding_dispatch(row)  # type: ignore[arg-type]
        self.assertFalse(recovered.should_dispatch)
        self.assertTrue(recovered.requires_lookup)
        self.assertEqual(recovered.purpose, "PROTECTIVE_STOP")
        self.assertNotIn("intent.purpose = 'ENTRY'", OUTSTANDING_DISPATCHES_SQL)

    def test_order_intent_state_machine_rejects_terminal_or_skipped_transitions(self) -> None:
        validate_intent_transition("PROPOSED", "RISK_ACCEPTED")
        validate_intent_transition("PARTIALLY_FILLED", "PARTIALLY_FILLED")
        with self.assertRaisesRegex(ValueError, "CLOSED -> SUBMITTING"):
            validate_intent_transition("CLOSED", "SUBMITTING")
        with self.assertRaisesRegex(ValueError, "PROPOSED -> ACKNOWLEDGED"):
            validate_intent_transition("PROPOSED", "ACKNOWLEDGED")

    def test_circuit_breaker_requires_an_explicit_safe_transition(self) -> None:
        validate_circuit_transition(None, "CLOSED")
        validate_circuit_transition("CLOSED", "OPEN")
        validate_circuit_transition("OPEN", "HALF_OPEN")
        validate_circuit_transition("HALF_OPEN", "CLOSED")
        with self.assertRaisesRegex(ValueError, "CLOSED -> HALF_OPEN"):
            validate_circuit_transition("CLOSED", "HALF_OPEN")

    def test_fill_rejects_naive_time_or_nonpositive_values(self) -> None:
        with self.assertRaisesRegex(ValueError, "positive"):
            FillObservation(
                order_intent_id=uuid.uuid4(),
                broker="alpaca-paper",
                broker_order_id="order-1",
                broker_fill_id="fill-1",
                quantity=Decimal("0"),
                price=Decimal("100"),
                executed_at=NOW,
                observed_at=NOW,
                raw_snapshot={},
            )
        with self.assertRaisesRegex(ValueError, "executed_at must be timezone-aware"):
            FillObservation(
                order_intent_id=uuid.uuid4(),
                broker="alpaca-paper",
                broker_order_id="order-1",
                broker_fill_id="fill-1",
                quantity=Decimal("1"),
                price=Decimal("100"),
                executed_at=datetime(2026, 9, 2, 16, 0),
                observed_at=NOW,
                raw_snapshot={},
            )

    def test_checkpoint_contract_carries_all_three_completeness_facts(self) -> None:
        draft = PreEntryBrokerCheckpointDraft(
            portfolio_id=uuid.uuid4(),
            broker="ALPACA_PAPER",
            account_status="ACTIVE",
            currency="USD",
            cash=Decimal("20000"),
            equity=Decimal("20000"),
            non_marginable_buying_power=Decimal("20000"),
            trading_blocked=False,
            account_blocked=False,
            trade_suspended_by_user=False,
            account_is_complete=True,
            positions_are_complete=True,
            open_orders_are_complete=True,
            recent_orders_are_complete=True,
            positions=(),
            expected_positions={},
            open_order_client_ids=(),
            recent_order_client_ids=(),
            required_notional=Decimal("800"),
            broker_observed_at=NOW,
            recorded_at=NOW,
            idempotency_key="bootstrap-run-1",
            known_terminal_recent_order_client_ids=(),
            known_terminal_recent_orders_are_complete=True,
            known_terminal_recent_orders_snapshot_hash="a" * 64,
            known_terminal_recent_orders_observed_after=datetime(
                2026, 8, 26, 16, 0, tzinfo=UTC
            ),
            known_terminal_recent_orders_observed_through=NOW,
        )
        self.assertTrue(draft.account_is_complete)
        self.assertTrue(draft.positions_are_complete)
        self.assertTrue(draft.open_orders_are_complete)
        self.assertTrue(draft.recent_orders_are_complete)
        self.assertTrue(draft.known_terminal_recent_orders_are_complete)

if __name__ == "__main__":
    unittest.main()
