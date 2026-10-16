"""PS-102: a broker-refused entry-side protective stop becomes terminal.

ADI 2026-10-13: the partial-fill stop ``sta-v1-c71ff3e1…`` (intent bd45cf52)
was refused with HTTP 403 (wash trade). ``record_dispatch_outcome`` appended
only the attempt ``REJECTED`` event, so the intent stayed ``SUBMITTING``, the
known-open-order read was never complete and every checkpoint after PS-101 was
``MISMATCH`` with ``KNOWN_OPEN_ORDERS_INCOMPLETE``.

Unit tests cover the read-only resolver, the worker hook and the health
summary; ``assert_postgres_ps102_rejected_entry_stop`` replays the live rows on
PostgreSQL (called from ``test_entry_claim_postgres.py``).
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest

from swing_trading_assistant.brokers import (
    AlpacaPaperError,
    AlpacaPaperOrder,
    AlpacaPaperOrderNotFound,
    PaperOrderSide,
    client_order_id_for,
)
from swing_trading_assistant.workflows.paper_execution import (
    RejectedProtectiveStop,
    RejectedProtectiveStopOutcome,
    RejectedProtectiveStopResolution,
    RejectedProtectiveStopResolver,
)

NOW = datetime(2026, 10, 13, 18, 0, tzinfo=UTC)
LEGACY = RejectedProtectiveStop(
    order_intent_id="bd45cf52-0000-4000-8000-000000000001",
    attempt_id="fe4b206a-0000-4000-8000-000000000002",
    client_order_id="sta-v1-c71ff3e1",
)


def _stop_order(client_order_id: str) -> AlpacaPaperOrder:
    return AlpacaPaperOrder(
        broker_order_id=str(uuid4()), client_order_id=client_order_id, symbol="ADI",
        quantity=Decimal(10), filled_quantity=Decimal(0), side=PaperOrderSide.SELL,
        order_type="stop", time_in_force="gtc", status="new", limit_price=None,
        stop_price=Decimal("396.20"), submitted_at=NOW.isoformat(), filled_at=None,
        canceled_at=None,
    )


class LookupBroker:
    """Read-only by construction: any write is a test failure."""

    def __init__(self, outcome: object) -> None:
        self.outcome = outcome
        self.lookups: list[str] = []

    def get_order_by_client_order_id(self, client_order_id: str) -> AlpacaPaperOrder:
        self.lookups.append(client_order_id)
        if isinstance(self.outcome, Exception):
            raise self.outcome
        assert isinstance(self.outcome, AlpacaPaperOrder)
        return self.outcome

    def submit_order(self, *_args: object, **_kwargs: object) -> None:
        raise AssertionError("PS-102 must never submit.")

    def cancel_order(self, *_args: object, **_kwargs: object) -> None:
        raise AssertionError("PS-102 must never cancel.")

    def replace_order(self, *_args: object, **_kwargs: object) -> None:
        raise AssertionError("PS-102 must never replace.")


class RecordingJournal:
    def __init__(self, stops: tuple[RejectedProtectiveStop, ...], *, closes: bool = True) -> None:
        self.stops = stops
        self.closes = closes
        self.resolved: list[tuple[RejectedProtectiveStop, datetime, datetime]] = []
        self.unresolved: list[tuple[RejectedProtectiveStop, RejectedProtectiveStopOutcome]] = []

    def list_unresolved_rejected_protective_stops(
        self, *, limit: int
    ) -> tuple[RejectedProtectiveStop, ...]:
        return self.stops[:limit]

    def resolve_rejected_protective_stop(
        self, *, stop: RejectedProtectiveStop, looked_up_at: datetime, recorded_at: datetime
    ) -> bool:
        self.resolved.append((stop, looked_up_at, recorded_at))
        return self.closes

    def record_rejected_protective_stop_unresolved(
        self,
        *,
        stop: RejectedProtectiveStop,
        outcome: RejectedProtectiveStopOutcome,
        recorded_at: datetime,
    ) -> None:
        self.unresolved.append((stop, outcome))


def _resolve(journal: RecordingJournal, broker: LookupBroker) -> RejectedProtectiveStopResolution:
    return RejectedProtectiveStopResolver(
        journal=journal, broker=broker, clock=lambda: NOW + timedelta(milliseconds=150),
    ).resolve_rejected_protective_stops(now=NOW)


def test_ps_102_not_found_lookup_is_the_absence_proof_that_closes_the_stop() -> None:
    journal = RecordingJournal((LEGACY,))
    broker = LookupBroker(
        AlpacaPaperOrderNotFound("Alpaca Paper get order by client ID found no matching order.")
    )

    result = _resolve(journal, broker)

    assert broker.lookups == [LEGACY.client_order_id]
    assert result == RejectedProtectiveStopResolution(
        broker_calls=1, resolved=(LEGACY.order_intent_id,), left_unresolved=(),
    )
    assert journal.resolved == [(LEGACY, NOW + timedelta(milliseconds=150), NOW)]
    assert journal.unresolved == []


@pytest.mark.parametrize(
    ("outcome", "expected"),
    [
        (AlpacaPaperError("Alpaca Paper get order by client ID failed with HTTP 500."),
         RejectedProtectiveStopOutcome.LOOKUP_UNRESOLVED),
        (AlpacaPaperError("Alpaca Paper get order by client ID request failed."),
         RejectedProtectiveStopOutcome.LOOKUP_UNRESOLVED),
        (_stop_order(LEGACY.client_order_id), RejectedProtectiveStopOutcome.ORDER_FOUND),
        (_stop_order("sta-v1-someone-else"), RejectedProtectiveStopOutcome.LOOKUP_UNRESOLVED),
    ],
)
def test_ps_102_ambiguous_or_found_lookup_leaves_the_row_unchanged(
    outcome: object, expected: RejectedProtectiveStopOutcome,
) -> None:
    journal = RecordingJournal((LEGACY,))
    broker = LookupBroker(outcome)

    result = _resolve(journal, broker)

    assert broker.lookups == [LEGACY.client_order_id]
    assert journal.resolved == []
    assert journal.unresolved == [(LEGACY, expected)]
    assert result.resolved == () and result.left_unresolved == (LEGACY.order_intent_id,)


def test_ps_102_row_that_changed_before_the_close_is_reported_not_forced() -> None:
    journal = RecordingJournal((LEGACY,), closes=False)
    result = _resolve(journal, LookupBroker(AlpacaPaperOrderNotFound("404")))
    assert result.resolved == () and result.left_unresolved == (LEGACY.order_intent_id,)


def test_ps_102_lookups_are_bounded_per_cycle() -> None:
    stops = tuple(
        replace(LEGACY, order_intent_id=str(uuid4()), client_order_id=f"sta-v1-{index}")
        for index in range(8)
    )
    broker = LookupBroker(AlpacaPaperOrderNotFound("404"))
    result = _resolve(RecordingJournal(stops), broker)
    assert result.broker_calls == len(broker.lookups) == 5
    with pytest.raises(ValueError):
        RejectedProtectiveStopResolver(journal=RecordingJournal(()), broker=broker, limit=0)


def test_ps_102_worker_resolves_before_the_preflight_and_contains_failures() -> None:
    from test_worker import NOW as WORKER_NOW
    from test_worker import FakeFactory, _preflight, _runtime, _settings

    from swing_trading_assistant.worker import run_worker_cycle

    class Resolver:
        def __init__(self, events: list[str], *, fail: bool = False) -> None:
            self.events = events
            self.fail = fail

        def resolve_rejected_protective_stops(
            self, *, now: datetime
        ) -> RejectedProtectiveStopResolution:
            assert now == WORKER_NOW
            self.events.append("ps102-resolve")
            if self.fail:
                raise RuntimeError("database unavailable")
            return RejectedProtectiveStopResolution(broker_calls=1, resolved=("x",))

    def cycle(resolver_fail: bool | None):
        events: list[str] = []
        runtime, _ = _runtime(events, preflight=_preflight(candidate_plan=None))
        if resolver_fail is not None:
            runtime = replace(
                runtime, rejected_stop_resolver=Resolver(events, fail=resolver_fail),
            )
        report = run_worker_cycle(
            settings=_settings(provider=True, paper=True),
            factory=FakeFactory(paper=runtime), now=WORKER_NOW,
        )
        return report, events

    baseline, baseline_events = cycle(None)
    resolved, events = cycle(False)
    failed, failed_events = cycle(True)

    assert "ps102-resolve" not in baseline_events
    for run in (events, failed_events):
        assert run.index("exit-recovery") < run.index("ps102-resolve") < run.index("preflight")
    # Resolution adds no reason code and a resolver failure changes nothing.
    assert (resolved.status, resolved.reason_codes) == (baseline.status, baseline.reason_codes)
    assert (failed.status, failed.reason_codes) == (baseline.status, baseline.reason_codes)


def test_ps_102_health_summary_names_the_checkpoint_code_and_ps_100_classifies_it() -> None:
    """PS-102 names the checkpoint codes; PS-100 (coordinator decision 2026-10-16)
    maps the two KNOWN_* codes to reconciliation_mismatch, critical only after the
    unchanged 600 s sustain. The other two named codes stay a degraded failure."""
    from scripts import cloud_healthcheck
    from scripts.cloud_health_alert import HealthAlertState, step

    live = {
        "mode": "PAPER", "status": "BLOCKED", "submission_attempted": False,
        "reason_codes": ["KNOWN_OPEN_ORDERS_INCOMPLETE"],
        "exit_application_statuses": ["APPLIED", "APPLIED", "APPLIED"],
    }
    # Still a failed worker cycle: the allowed BLOCKED sole codes are unchanged.
    for code in (
        "KNOWN_OPEN_ORDERS_INCOMPLETE", "KNOWN_TERMINAL_RECENT_ORDERS_INCOMPLETE",
        "PORTFOLIO_COMMITMENT_INCOMPLETE", "PREFLIGHT_INPUT_INCOMPLETE",
    ):
        assert not cloud_healthcheck._runtime_report_healthy(
            "worker", {**live, "reason_codes": [code]},
        )

    def health(code: str | None) -> dict[str, object]:
        failures = [] if code is None else [{**live, "reason_codes": [code]}]
        report: dict[str, object] = {
            "checks": {}, "failed": [], "session_open": True,
            "worker_failure_reports": [
                cloud_healthcheck._worker_failure_summary(item) for item in failures
            ],
        }
        report["conditions"] = cloud_healthcheck.classify(report, now=NOW)
        return report

    for code in ("KNOWN_OPEN_ORDERS_INCOMPLETE", "KNOWN_TERMINAL_RECENT_ORDERS_INCOMPLETE"):
        summary = cloud_healthcheck._worker_failure_summary({**live, "reason_codes": [code]})
        assert summary["reason_codes"] == [code]  # named, not UNKNOWN
        signals = cloud_healthcheck._worker_signals([summary], [])
        assert signals["reconciliation"] == [code]
        assert signals["other_failure"] is False
        conditions = {item["key"]: item for item in health(code)["conditions"]}
        assert set(conditions) == {"reconciliation_mismatch"}
        assert conditions["reconciliation_mismatch"]["severity"] == "critical"
        assert conditions["reconciliation_mismatch"]["sustain_seconds"] == 600

        def pages(samples: list[dict[str, object]]) -> list[tuple[str, ...]]:
            state = HealthAlertState()
            out = []
            for index, report in enumerate(samples):
                state, _, page = step(report, state, now=NOW + timedelta(minutes=index))
                out.append(page)
            return out

        # One cycle (within the 2-minute window, then clear) never pages.
        assert all(page == () for page in pages([health(code)] * 3 + [health(None)] * 15))
        # Sustained: no page through 9 minutes, a page at 10 (RECONCILIATION_SUSTAIN).
        sustained = pages([health(code)] * 11)
        assert all(page == () for page in sustained[:-1])
        assert sustained[-1] == ("reconciliation_mismatch",)
        assert pages([health(code)] * 10)[-1] == ()

    for code in ("PORTFOLIO_COMMITMENT_INCOMPLETE", "PREFLIGHT_INPUT_INCOMPLETE"):
        summary = cloud_healthcheck._worker_failure_summary({**live, "reason_codes": [code]})
        named = cloud_healthcheck._worker_signals([summary], [])
        unknown = cloud_healthcheck._worker_signals(
            [{**summary, "reason_codes": ["UNKNOWN"]}], [],
        )
        assert named["other_failure"] is unknown["other_failure"] is True
        for key in ("unprotected", "reconciliation", "required_exit", "quarantine",
                    "exit_discrepancy", "stale_only_cycles"):
            assert named[key] == unknown[key]


# Real PostgreSQL journal (called from the rolled-back claimed-plan fixture in
# test_entry_claim_postgres.py; each case runs in its own savepoint).


def assert_postgres_ps102_rejected_entry_stop(factory, connection, plan, portfolio_id, now):
    """Replay the live ADI rows, then close the refused stop both ways."""
    from sqlalchemy import text
    from test_ps101_quarantined_partial_entry import WASH_TRADE

    from swing_trading_assistant.execution import (
        BrokerOrderObservation,
        BrokerOrderStatus,
        CommandKind,
        EligibilityOutcome,
        EligibilityReview,
        apply_broker_observation,
        new_paper_execution,
        quarantine_execution,
        request_submission,
    )
    from swing_trading_assistant.persistence.paper_execution import (
        _known_open_orders_from_session,
        _known_terminal_recent_orders_from_session,
    )
    from swing_trading_assistant.persistence.paper_workflow import (
        PostgresPaperExecutionJournal,
        _append_attempt_event,
    )
    from swing_trading_assistant.workflows.paper_execution import DispatchOutcome

    assert plan.quantity >= 2
    filled = max(1, plan.quantity // 3)
    journal = PostgresPaperExecutionJournal(factory)
    requested = request_submission(
        new_paper_execution(plan), plan, EligibilityReview(EligibilityOutcome.ELIGIBLE, (), ()),
    )
    dispatch = journal.prepare_entry_submission(
        plan=plan, execution=requested.execution, command=requested.commands[0], prepared_at=now,
    )
    assert journal.mark_dispatch_sent(dispatch_id=dispatch.dispatch_id, sent_at=now)
    entry_id = str(uuid4())
    client_id = requested.execution.client_order_id

    def entry(status: str, quantity_filled: int) -> AlpacaPaperOrder:
        return AlpacaPaperOrder(
            broker_order_id=entry_id, client_order_id=client_id, symbol=plan.symbol,
            quantity=Decimal(plan.quantity), filled_quantity=Decimal(quantity_filled),
            side=PaperOrderSide.BUY, order_type="limit", time_in_force="day", status=status,
            limit_price=plan.maximum_entry, stop_price=None, submitted_at=now.isoformat(),
            filled_at=None, canceled_at=None,
        )

    def observation(status, quantity_filled, at):
        return BrokerOrderObservation(
            broker_order_id=entry_id, client_order_id=client_id, symbol=plan.symbol,
            side="BUY", requested_quantity=plan.quantity, limit_price=plan.maximum_entry,
            status=status, cumulative_filled_quantity=quantity_filled, observed_at=at,
        )

    acknowledged = entry("new", 0)
    journal.record_dispatch_outcome(
        dispatch_id=dispatch.dispatch_id, outcome=DispatchOutcome.ACKNOWLEDGED,
        broker_order=acknowledged, recorded_at=now,
    )
    submitted = apply_broker_observation(
        requested.execution, plan, observation(BrokerOrderStatus.NEW, 0, now),
    )
    journal.journal_transition(
        plan=plan, transition=submitted, broker_order=acknowledged, recorded_at=now,
    )
    partial_at = now + timedelta(seconds=2)
    partial = apply_broker_observation(
        submitted.execution, plan,
        observation(BrokerOrderStatus.PARTIALLY_FILLED, filled, partial_at),
    )
    followups = journal.journal_transition(
        plan=plan, transition=partial, broker_order=entry("partially_filled", filled),
        recorded_at=partial_at,
    )
    protect = next(d for d in followups if d.command.kind is CommandKind.ENSURE_PROTECTIVE_STOP)
    cancel = next(d for d in followups if d.command.kind is CommandKind.CANCEL_ENTRY_REMAINDER)
    stop_client_id = client_order_id_for(protect.command.idempotency_key)
    assert journal.mark_dispatch_sent(dispatch_id=protect.dispatch_id, sent_at=partial_at)
    assert journal.mark_dispatch_sent(dispatch_id=cancel.dispatch_id, sent_at=partial_at)
    journal.record_dispatch_outcome(
        dispatch_id=cancel.dispatch_id, outcome=DispatchOutcome.CANCEL_REQUESTED,
        broker_order=None, recorded_at=partial_at,
    )
    stop_intent = connection.execute(text(
        "SELECT id FROM order_intents WHERE client_order_id=:id"
    ), {"id": stop_client_id}).scalar_one()
    stop_attempt = connection.execute(text(
        "SELECT attempt_id FROM paper_dispatches WHERE id=:id"
    ), {"id": protect.dispatch_id}).scalar_one()
    cycle_at = partial_at + timedelta(seconds=34)

    def stop_states() -> list[str]:
        return list(connection.execute(text(
            "SELECT state FROM order_intent_events WHERE order_intent_id=:id "
            "ORDER BY event_version"
        ), {"id": stop_intent}).scalars().all())

    def stop_attempt_events() -> list[str]:
        return list(connection.execute(text(
            "SELECT event_type FROM paper_order_attempt_events WHERE attempt_id=:id "
            "ORDER BY event_sequence"
        ), {"id": stop_attempt}).scalars().all())

    def known(at: datetime):
        with factory.begin() as session:
            opened = _known_open_orders_from_session(
                session, portfolio_id=portfolio_id, observed_through=at, limit=500,
            )
            terminal = _known_terminal_recent_orders_from_session(
                session, portfolio_id=portfolio_id, observed_after=at - timedelta(days=7),
                observed_through=at, limit=500,
            )
        return opened, terminal

    def quarantine() -> None:
        quarantined = quarantine_execution(partial.execution, "PROTECTIVE_SUBMISSION_REJECTED")
        journal.journal_transition(
            plan=plan, transition=quarantined, broker_order=None, recorded_at=partial_at,
        )
        canceled = apply_broker_observation(
            quarantined.execution, plan,
            observation(BrokerOrderStatus.CANCELED, filled, cycle_at),
        )
        journal.journal_transition(
            plan=plan, transition=canceled, broker_order=entry("canceled", filled),
            recorded_at=cycle_at,
        )

    def audits(action: str) -> list[dict]:
        return list(connection.execute(text(
            "SELECT event_data FROM audit_events WHERE action=:action AND entity_id=:id"
        ), {"action": action, "id": stop_intent}).scalars().all())

    # (1) A refusal recorded now closes the intent in the same transaction.
    with connection.begin_nested() as savepoint:
        journal.record_dispatch_outcome(
            dispatch_id=protect.dispatch_id, outcome=DispatchOutcome.REJECTED,
            broker_order=None, recorded_at=partial_at, rejection=WASH_TRADE.rejection_details(),
        )
        quarantine()
        assert stop_states()[-2:] == ["SUBMITTING", "REJECTED"]
        assert stop_attempt_events() == ["SENT", "REJECTED"]
        reason, data = connection.execute(text(
            "SELECT reason_code, event_data FROM order_intent_events WHERE order_intent_id=:id "
            "ORDER BY event_version DESC LIMIT 1"
        ), {"id": stop_intent}).one()
        assert reason == "BROKER_SUBMISSION_REJECTED"
        assert data["safety_rule"] == "PS-102" and data["attempt_id"] == str(stop_attempt)
        # Replaying the outcome changes nothing.
        journal.record_dispatch_outcome(
            dispatch_id=protect.dispatch_id, outcome=DispatchOutcome.REJECTED,
            broker_order=None, recorded_at=partial_at, rejection=WASH_TRADE.rejection_details(),
        )
        assert stop_states()[-2:] == ["SUBMITTING", "REJECTED"]
        opened, terminal = known(cycle_at)
        assert opened.complete and opened.discrepancy_codes == ()
        assert stop_client_id not in opened.client_order_ids
        assert terminal.complete and terminal.discrepancy_codes == ()
        assert stop_client_id not in terminal.client_order_ids
        assert all(i.client_order_id != stop_client_id for i in terminal.identities)
        assert journal.list_unresolved_rejected_protective_stops(limit=5) == ()
        savepoint.rollback()

    # (2) The live legacy row: the pre-PS-102 writer appended only the attempt
    # event (no broker_rejection fields), so the intent stays SUBMITTING.
    def legacy_reject() -> None:
        with factory.begin() as session:
            _append_attempt_event(
                session, attempt_id=stop_attempt, event_type="REJECTED",
                event_data={"outcome": "REJECTED"},
                key=f"dispatch-outcome:{protect.dispatch_id}:REJECTED", observed_at=partial_at,
            )

    class Broker(LookupBroker):
        pass

    from swing_trading_assistant.workflows.paper_execution import (
        RejectedProtectiveStopResolver as Resolver,
    )

    with connection.begin_nested() as savepoint:
        # Not a candidate while the attempt is only SENT (ambiguous).
        assert journal.list_unresolved_rejected_protective_stops(limit=5) == ()
        legacy_reject()
        quarantine()
        assert stop_states()[-1] == "SUBMITTING"
        assert stop_attempt_events() == ["SENT", "REJECTED"]
        opened, _ = known(cycle_at)
        assert not opened.complete
        assert "RECENT_ORDER_BROKER_OUTCOME_UNVERIFIED" in opened.discrepancy_codes
        candidates = journal.list_unresolved_rejected_protective_stops(limit=5)
        assert candidates == (
            RejectedProtectiveStop(str(stop_intent), str(stop_attempt), stop_client_id),
        )

        # Ambiguous lookups (error, found order): unchanged, reported once each.
        for outcome in (AlpacaPaperError("HTTP 500"), _stop_order(stop_client_id)):
            for _ in range(2):
                broker = Broker(outcome)
                result = Resolver(journal=journal, broker=broker).resolve_rejected_protective_stops(
                    now=cycle_at,
                )
                assert broker.lookups == [stop_client_id] and result.resolved == ()
            assert stop_states()[-1] == "SUBMITTING"
        assert sorted(
            row["outcome"] for row in audits("PAPER_REJECTED_PROTECTIVE_STOP_LEFT_UNRESOLVED")
        ) == ["LOOKUP_UNRESOLVED", "ORDER_FOUND"]
        assert not known(cycle_at)[0].complete

        # Absence proof: HTTP 404 by client order ID closes it, append-only.
        broker = Broker(AlpacaPaperOrderNotFound("404"))
        looked_up = cycle_at + timedelta(milliseconds=120)
        result = Resolver(
            journal=journal, broker=broker, clock=lambda: looked_up,
        ).resolve_rejected_protective_stops(now=cycle_at)
        assert broker.lookups == [stop_client_id]
        assert result.resolved == (str(stop_intent),)
        assert stop_states()[-2:] == ["SUBMITTING", "REJECTED"]
        assert stop_attempt_events() == ["SENT", "REJECTED"]
        reason, data = connection.execute(text(
            "SELECT reason_code, event_data FROM order_intent_events WHERE order_intent_id=:id "
            "ORDER BY event_version DESC LIMIT 1"
        ), {"id": stop_intent}).one()
        assert reason == "BROKER_SUBMISSION_REJECTED_RECONCILED"
        assert data["lookup"] == {
            "method": "GET_ORDER_BY_CLIENT_ORDER_ID", "client_order_id": stop_client_id,
            "result": "NOT_FOUND", "http_status": 404,
            "looked_up_at": looked_up.astimezone(UTC).isoformat(),
        }
        assert len(audits("PAPER_REJECTED_PROTECTIVE_STOP_RECONCILED")) == 1
        opened, terminal = known(cycle_at + timedelta(seconds=1))
        assert opened.complete and opened.discrepancy_codes == ()
        assert terminal.complete and stop_client_id not in terminal.client_order_ids
        # Idempotent: the next cycle has no candidate and makes no broker call.
        broker = Broker(AlpacaPaperOrderNotFound("404"))
        again = Resolver(journal=journal, broker=broker).resolve_rejected_protective_stops(
            now=cycle_at + timedelta(seconds=34),
        )
        assert again.broker_calls == 0 and broker.lookups == []
        assert not journal.resolve_rejected_protective_stop(
            stop=candidates[0], looked_up_at=looked_up, recorded_at=cycle_at,
        )
        assert stop_states().count("REJECTED") == 1
        savepoint.rollback()

    # (3) Never a candidate once any broker order was observed for the stop (the
    # remainder cancel, another purpose, is never one either).
    from swing_trading_assistant.persistence.paper_workflow import _append_broker_order

    with connection.begin_nested() as savepoint:
        legacy_reject()
        assert len(journal.list_unresolved_rejected_protective_stops(limit=5)) == 1
        with factory.begin() as session:
            _append_broker_order(
                session, intent_id=stop_intent,
                order=replace(_stop_order(stop_client_id), symbol=plan.symbol,
                              quantity=Decimal(filled), stop_price=plan.initial_stop),
                observed_at=cycle_at,
            )
        assert journal.list_unresolved_rejected_protective_stops(limit=5) == ()
        assert stop_states()[-1] == "SUBMITTING"
        savepoint.rollback()
