"""Manual references preserve cash across reports and unknown execution."""

import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from swing_trading_assistant.opportunities import EntryWindow, Opportunity, OpportunitySnapshot
from swing_trading_assistant.owner_opportunities import (
    ManualFeedback,
    ReferenceBudget,
    import_feedback,
    prepare_references,
    reference_quantity,
    render_reference_section,
)

# prepare_references floors `now` to PostgreSQL clock_timestamp(), so a fixed test clock
# must stay ahead of the real one or allocations are stamped with wall-clock time.
# A far-future Monday keeps every PostgreSQL test deterministic.
NOW = datetime(2099, 9, 28, 14, tzinfo=UTC)


def opportunity(symbol="TEST", **changes):
    values = dict(
        rank=1,
        symbol=symbol,
        evaluation_id=uuid.uuid4(),
        source_decision_hash="a" * 64,
        source_input_hash="b" * 64,
        signal_session=NOW.date(),
        strategy_id="test",
        strategy_version="v1",
        parameter_hash="c" * 64,
        signal_status="ACCEPTED",
        rationale="Research only",
        entry_trigger="99",
        maximum_entry="100",
        initial_stop="95",
        pullback_low="96",
        fixed_signal_atr14="2",
        exit_guidance="Existing plan",
        valid_from=NOW,
        expires_at=NOW + timedelta(days=1, hours=6),
        entry_windows=(
            EntryWindow(opens_at=NOW, closes_at=NOW + timedelta(hours=6)),
            EntryWindow(
                opens_at=NOW + timedelta(days=1), closes_at=NOW + timedelta(days=1, hours=6)
            ),
        ),
        entry_status="WINDOW_OPEN_PRICE_UNCHECKED",
    )
    return Opportunity(**(values | changes))


def snapshot(*items):
    return OpportunitySnapshot(
        generated_at=NOW, status="AVAILABLE", reasons=(), evaluated_symbols=100, items=items
    )


def feedback(row, kind, quantity="0", price="0", **changes):
    return ManualFeedback(
        external_id=str(uuid.uuid4()),
        allocation_id=row["id"],
        kind=kind,
        quantity=quantity,
        price=price,
        occurred_at=NOW,
        user_confirmed=True,
        **changes,
    )


def test_quantity_uses_worst_allowed_price_and_all_caps():
    assert reference_quantity(opportunity(), ReferenceBudget(), Decimal(0), Decimal(0)) == 20
    assert reference_quantity(opportunity(), ReferenceBudget(), Decimal(14950), Decimal(0)) == 0
    assert reference_quantity(opportunity(), ReferenceBudget(), Decimal(0), Decimal(295)) == 1
    with pytest.raises(ValueError):
        ReferenceBudget(per_position_risk=101)
    with pytest.raises(ValueError):
        ReferenceBudget(cash=1000)


def test_feedback_requires_explicit_attestation_and_finite_values():
    with pytest.raises(ValueError):
        ManualFeedback(
            external_id="x",
            allocation_id=uuid.uuid4(),
            kind="BUY_FILL",
            occurred_at=NOW,
            quantity=1,
            price=100,
            user_confirmed=False,
        )
    with pytest.raises(ValueError):
        feedback({"id": uuid.uuid4()}, "BUY_FILL", "NaN", "100")


@pytest.fixture
def factory():
    if os.environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("requires dedicated migrated PostgreSQL database")
    engine = create_engine(os.environ["DATABASE_URL"])
    # Dedicated database run only. Random setup identities let evidence remain append-only.
    yield sessionmaker(engine)
    engine.dispose()


def test_pg_budget_dedupe_expiry_partial_fills_and_release(factory):
    symbols = ["T" + uuid.uuid4().hex[:8].upper() for _ in range(4)]
    cohort = snapshot(*(opportunity(symbol) for symbol in symbols))
    gate = "swing_trading_assistant.owner_opportunities.qualification"
    with patch(gate, return_value=(True, "QUALIFIED", "d" * 64)):
        with factory.begin() as session:
            rows, _ = prepare_references(session, cohort, now=NOW)
            assert len(rows) == 3
            again, _ = prepare_references(session, cohort, now=NOW)
            assert [x["id"] for x in again] == [x["id"] for x in rows]
            assert sum(x["reserved_risk"] for x in rows) == 300
        with factory.begin() as session:
            expired, _ = prepare_references(session, cohort, now=NOW + timedelta(days=3))
            assert expired == []
            occupied = session.execute(
                text("SELECT count(*) FROM owner_reference_allocations WHERE state<>'RELEASED'")
            ).scalar_one()
            assert occupied == 3  # expiration cannot assume no manual fill
            fill = feedback(rows[0], "BUY_FILL", "10", "100")
            assert import_feedback(session, fill, now=NOW)
            assert not import_feedback(session, fill, now=NOW)
            with pytest.raises(ValueError):
                import_feedback(session, fill.model_copy(update={"price": Decimal(101)}), now=NOW)
            with pytest.raises(ValueError):
                import_feedback(session, feedback(rows[0], "UNFILLED"), now=NOW)
            import_feedback(session, feedback(rows[0], "SELL_FILL", "5", "110"), now=NOW)
            import_feedback(session, feedback(rows[0], "CANCEL_REMAINDER"), now=NOW)
            assert (
                session.execute(
                    text("SELECT state FROM owner_reference_allocations WHERE id=:id"),
                    {"id": rows[0]["id"]},
                ).scalar_one()
                == "USER_FILLED"
            )
            import_feedback(session, feedback(rows[0], "SELL_FILL", "5", "110"), now=NOW)
            assert (
                session.execute(
                    text("SELECT state FROM owner_reference_allocations WHERE id=:id"),
                    {"id": rows[0]["id"]},
                ).scalar_one()
                == "RELEASED"
            )
            for row in rows[1:]:
                import_feedback(session, feedback(row, "UNFILLED"), now=NOW)


def test_pg_concurrent_reports_never_double_allocate(factory):
    cohort = snapshot(*(opportunity("C" + uuid.uuid4().hex[:8].upper()) for _ in range(5)))

    def allocate():
        with factory.begin() as session:
            return prepare_references(session, cohort, now=NOW)[0]

    with patch(
        "swing_trading_assistant.owner_opportunities.qualification",
        return_value=(True, "QUALIFIED", "d" * 64),
    ):
        with ThreadPoolExecutor(max_workers=3) as executor:
            batches = list(executor.map(lambda _: allocate(), range(3)))
        assert len(batches[0]) == 3
        assert all(
            {row["id"] for row in batch} == {row["id"] for row in batches[0]} for batch in batches
        )
        with factory.begin() as session:
            for row in batches[0]:
                import_feedback(session, feedback(row, "UNFILLED"), now=NOW)


def test_pg_unqualified_never_allocates(factory):
    with (
        patch(
            "swing_trading_assistant.owner_opportunities.qualification",
            return_value=(False, "RESEARCH_ONLY", None),
        ),
        factory.begin() as session,
    ):
        rows, reason = prepare_references(session, snapshot(opportunity()), now=NOW)
        assert not rows and reason.startswith("RESEARCH_ONLY")


def test_empty_email_explains_learning_and_never_invents_fill():
    body = render_reference_section(
        [],
        "RESEARCH_ONLY",
        now=NOW,
        learning={"reason_codes": ["LOW_SAMPLE"], "next_conditions": ["NEW_CLOSED_TRADE"]},
    )
    assert "No qualified manual opportunity" in body
    assert "LOW_SAMPLE" in body and "NEW_CLOSED_TRADE" in body
    assert "Not verified balance, equity or buying power" in body
    assert "Research is not an entry instruction" in body


def test_manual_section_is_present_in_actual_advisor_renderer():
    from swing_trading_assistant.notifier import render_advisor_email

    row = {
        "signal_session": "2026-09-28",
        "strategy_id": "test",
        "strategy_version": "v1",
        "model": "test",
        "prompt_version": "test",
        "input_tokens": 0,
        "output_tokens": 0,
        "report": {},
    }
    _, body = render_advisor_email(row, manual_reference_section="REFERENCE CAPS AND EXPIRY")
    assert "REFERENCE CAPS AND EXPIRY" in body


def test_pg_oversize_partial_fill_and_budget_reduction_suppress_old_advice(factory):
    cohort = snapshot(
        opportunity("O" + uuid.uuid4().hex[:8].upper()),
        opportunity("P" + uuid.uuid4().hex[:8].upper()),
    )
    with (
        patch(
            "swing_trading_assistant.owner_opportunities.qualification",
            return_value=(True, "QUALIFIED", "d" * 64),
        ),
        factory.begin() as session,
    ):
        rows, _ = prepare_references(session, cohort, now=NOW)
        assert len(rows) == 2
        smaller = ReferenceBudget(per_position_risk=Decimal(50))
        assert prepare_references(session, cohort, now=NOW, budget=smaller)[0] == []
        import_feedback(session, feedback(rows[0], "BUY_FILL", "10", "120"), now=NOW)
        updated = session.execute(
            text(
                "SELECT reserved_cash,reserved_risk FROM owner_reference_allocations WHERE id=:id"
            ),
            {"id": rows[0]["id"]},
        ).one()
        assert updated.reserved_cash == 2200  # 1200 actual + 10 pending shares at maximum
        assert updated.reserved_risk == 300  # 250 actual + 50 pending
        assert prepare_references(session, cohort, now=NOW)[0] == []
        import_feedback(session, feedback(rows[0], "CANCEL_REMAINDER"), now=NOW)
        import_feedback(session, feedback(rows[0], "SELL_FILL", "10", "110"), now=NOW)
        import_feedback(session, feedback(rows[1], "UNFILLED"), now=NOW)


def test_pg_real_qualification_empty_authority_is_research(factory):
    with factory.begin() as session:
        rows, reason = prepare_references(session, snapshot(opportunity()), now=NOW)
        assert not rows and reason.startswith("CURRENT_STRATEGY_EVIDENCE_MISMATCH")


def test_pg_notifier_real_outbox_rechecks_and_dedupes(factory):
    from swing_trading_assistant.notifier import PostgresNotificationRepository

    cohort = snapshot(opportunity("N" + uuid.uuid4().hex[:8].upper()))
    repository = PostgresNotificationRepository(factory)
    recipient = uuid.uuid4().hex * 2
    with (
        patch(
            "swing_trading_assistant.notifier.PostgresOpportunityRepository.latest",
            return_value=cohort,
        ),
        patch(
            "swing_trading_assistant.owner_opportunities.qualification",
            return_value=(True, "QUALIFIED", "d" * 64),
        ),
    ):
        assert (
            repository.enqueue_advisor_reports(recipient_hash=recipient, not_before=NOW, now=NOW)
            == 1
        )
        assert (
            repository.enqueue_advisor_reports(recipient_hash=recipient, not_before=NOW, now=NOW)
            == 0
        )
        pending = repository.claim(now=NOW)
        assert pending is not None
        assert pending.subject.startswith("[Swing] LAB signal (unproven): BUY N")
        assert pending.subject.endswith("\u2264 100")
        assert "20 shares = $2000.00" in pending.body and "GTC stop" in pending.body
        assert len(pending.body.splitlines()) <= 10
        repository.mark_sent(notification=pending, now=NOW)
        # Same source after its window has ended must emit one withdrawal, not a BUY.
        late = NOW + timedelta(days=3)
        assert (
            repository.enqueue_advisor_reports(recipient_hash=recipient, not_before=NOW, now=late)
            == 1
        )
        pending = repository.claim(now=late)
        assert pending is not None
        assert (
            pending.subject.startswith("[Swing] LAB signal (unproven): EXPIRED ")
            and "BUY" not in pending.subject
        )
        assert len(pending.body.splitlines()) == 1
        repository.mark_sent(notification=pending, now=late)
        assert (
            repository.enqueue_advisor_reports(recipient_hash=recipient, not_before=NOW, now=late)
            == 0
        )
        with factory.begin() as session:
            row = dict(
                session.execute(
                    text("SELECT * FROM owner_reference_allocations WHERE state='RESERVED'")
                )
                .mappings()
                .one()
            )
            import_feedback(session, feedback(row, "UNFILLED"), now=late)


@pytest.mark.parametrize(
    "broken",
    [
        None,
        "hypothesis",
        "parameters",
        "future_trial",
        "incomplete",
        "experimental",
        "frozen",
        "live",
    ],
)
def test_pg_qualification_binds_real_query_to_activated_evidence(factory, broken):
    import hashlib
    import json

    from swing_trading_assistant.owner_opportunities import qualification

    with factory.begin() as session:
        # Real PostgreSQL column types, isolated table copies to exercise inconsistent evidence.
        for table in (
            "strategy_versions",
            "strategy_trials",
            "strategy_hypotheses",
            "strategy_parameter_sets",
            "paper_strategy_activation_events",
        ):
            session.execute(
                text(
                    f"CREATE TEMP TABLE {table} ON COMMIT DROP AS "
                    f"SELECT * FROM public.{table} WITH NO DATA"
                )
            )
        strategy, trial, hypothesis = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        parameters = {"test": "frozen-parameters"}
        digest = hashlib.sha256(
            json.dumps(
                {"schema_version": "1.0", "parameters": parameters},
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        session.execute(
            text(
                "INSERT INTO strategy_versions(id,strategy_id,version,parameter_hash) "
                "VALUES (:id,'test','v1',:hash)"
            ),
            {"id": strategy, "hash": digest},
        )
        session.execute(
            text("INSERT INTO strategy_hypotheses(id,complete,executable) VALUES (:id,true,false)"),
            {"id": hypothesis},
        )
        session.execute(
            text(
                "INSERT INTO strategy_parameter_sets(strategy_version_id, "
                "source_hypothesis_id,schema_version,parameter_hash,parameters) "
                "VALUES (:id,:hypothesis,'1.0',:hash,CAST(:parameters AS jsonb))"
            ),
            {
                "id": strategy,
                "hypothesis": uuid.uuid4() if broken == "hypothesis" else hypothesis,
                "hash": digest,
                "parameters": json.dumps({} if broken == "parameters" else parameters),
            },
        )
        session.execute(
            text(
                "INSERT INTO strategy_trials(id,hypothesis_id,status,complete,"
                "promotable,trial_hash,created_at) VALUES "
                "(:id,:hypothesis,'QUALIFIED',:complete,true,:hash,:created)"
            ),
            {
                "id": trial,
                "hypothesis": hypothesis,
                "complete": broken != "incomplete",
                "hash": "e" * 64,
                "created": NOW + timedelta(days=1) if broken == "future_trial" else NOW,
            },
        )
        session.execute(
            text(
                "INSERT INTO paper_strategy_activation_events(id,strategy_version_id,"
                "trial_id,action,paper_authority,live_authority,occurred_at) VALUES "
                "(:id,:strategy,:trial,:action,true,:live,:now)"
            ),
            {
                "id": uuid.uuid4(),
                "strategy": strategy,
                "trial": trial,
                "action": {"experimental": "EXPERIMENTAL", "frozen": "FROZEN"}.get(
                    broken, "PROMOTED"
                ),
                "live": broken == "live",
                "now": NOW,
            },
        )
        cohort = snapshot(opportunity()).model_copy(
            update={"strategy_id": "test", "strategy_version": "v1", "parameter_hash": digest}
        )
        allowed, _, _ = qualification(session, cohort, NOW)
        assert allowed is (broken is None)


def test_exit_guidance_preserves_fixed_policy_and_labels_conditional_policy():
    from swing_trading_assistant.opportunities import opportunity_exit_guidance

    fixed = opportunity_exit_guidance("fixed-10-v1")
    conditional = opportunity_exit_guidance("conditional-hold-v1")
    assert "holding session 10" in fixed and "session 15" not in fixed
    assert "From session 10" in conditional and "Hard exit by session 15" in conditional
    assert len(fixed) <= 1000 and len(conditional) <= 1000
    with pytest.raises(ValueError):
        opportunity_exit_guidance("unknown")


def test_learning_i_interface_and_declared_capital_are_visible():
    body = render_reference_section([], "STRATEGY_NOT_QUALIFIED_RESEARCH_ONLY", now=NOW,
        learning={"reason_codes": ["WAITING_EVIDENCE"],
                  "next_condition": "Need more evidence",
                  "next_conditions": ["Need more evidence"],
                  "wait_reasons": ["NONTERMINAL_ENTRY"],
                  "prerequisite_research_eligible": False,
                  "authoritative_gate_status": "WAITING_SAFE_WINDOW"})
    for expected in ("No qualified manual opportunity", "Owner-declared at least USD 100,000",
                     "Not verified balance", "external manual activity are UNKNOWN",
                     "WAITING_SAFE_WINDOW", "NONTERMINAL_ENTRY", "Need more evidence"):
        assert expected in body
