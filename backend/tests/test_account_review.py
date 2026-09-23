"""Persisted offline vertical slice must not create broker execution authority."""

import json
import subprocess
import sys
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError

from swing_trading_assistant.account_review import (
    AccountSnapshot,
    FixtureImport,
    FixtureReviewStore,
    ReviewEvent,
    analyze_portfolio,
)

NOW = datetime(2026, 9, 22, 15, tzinfo=UTC)
EXAMPLE = Path(__file__).parents[1] / "examples/account-review-fixture.json"


def bundle():
    return FixtureImport.model_validate_json(EXAMPLE.read_text())


@pytest.fixture
def store(tmp_path):
    result = FixtureReviewStore(tmp_path / "review.sqlite")
    yield result
    result.close()


def event(b, kind="DECISION", **changes):
    values = dict(event_id=uuid4(), account_id=b.snapshot.account_id, dataset="FIXTURE",
                  recommendation_id=b.recommendations[0].recommendation_id,
                  account_kind=b.snapshot.account_kind, kind=kind, occurred_at=NOW,
                  note="Synthetic manual evidence; not a broker action")
    if kind == "DECISION":
        values["decision"] = "APPROVED"
    elif kind == "FILL":
        values.update(execution_id="fixture-fill-1", side="BUY", quantity="2",
                      price="101", fees="1")
    values.update(changes)
    return ReviewEvent.model_validate(values)


def test_import_review_persists_idempotently_and_retains_legacy_boundary(tmp_path):
    path = tmp_path / "review.sqlite"
    b = bundle()
    store = FixtureReviewStore(path)
    store.import_fixture(b, now=NOW)
    store.import_fixture(b, now=NOW)
    store.close()
    store = FixtureReviewStore(path)
    report = store.review(b.snapshot.account_id, now=NOW)
    assert report["dataset"] == "FIXTURE" and not report["production_performance_eligible"]
    assert not report["execution_authority"]
    assert len(report["recommendations"]) == 1
    item = report["recommendations"][0]
    assert item["executable_quantity"] is None
    assert item["llm_analysis"] is None and item["owner_decision"] == "UNDECIDED"
    assert "EXISTING_HOLDING_NOT_SWING_MANAGED" in item["evidence_gaps"]
    assert not item["portfolio_impact"]["holding_stop_or_clock_modified"]
    assert report["portfolio_analysis"]["long_term_symbols"] == ["TEST"]
    assert report["portfolio_analysis"]["as_of_holdings_weights"] == {"TEST": "1"}
    store.close()


def test_missing_stale_and_superseded_evidence_remain_explicit(store):
    b = bundle()
    raw = b.model_dump(mode="json")
    raw["snapshot"].update(completeness="PARTIAL", holdings=None, pending_orders=None,
                           cash=None, buying_power=None)
    raw["mandate"].update(horizon=None, risk_budget_per_trade=None, cash_reserve=None)
    b = FixtureImport.model_validate(raw)
    store.import_fixture(b, now=NOW)
    result = store.review(b.snapshot.account_id, now=NOW + timedelta(minutes=10))
    item = result["recommendations"][0]
    assert {"ACCOUNT_SNAPSHOT_STALE_OR_FUTURE", "ACCOUNT_SNAPSHOT_PARTIAL",
            "HOLDINGS_UNKNOWN", "PENDING_ORDERS_UNKNOWN", "RISK_BUDGET_UNKNOWN",
            "CASH_NEEDS_UNKNOWN", "HORIZON_UNKNOWN"} <= set(item["evidence_gaps"])
    assert item["executable_quantity"] is None
    assert result["portfolio_analysis"]["as_of_total_holdings_value"] is None
    raw["snapshot"].update(snapshot_id=str(uuid4()), observed_at=NOW.isoformat())
    raw["recommendations"] = []
    store.import_fixture(FixtureImport.model_validate(raw), now=NOW)
    # Use a strictly newer source timestamp, not ingestion time, for supersession.
    raw["snapshot"].update(snapshot_id=str(uuid4()),
                           observed_at=(NOW + timedelta(seconds=1)).isoformat())
    store.import_fixture(FixtureImport.model_validate(raw), now=NOW + timedelta(seconds=1))
    assert "SNAPSHOT_SUPERSEDED" in store.review(
        b.snapshot.account_id, now=NOW + timedelta(seconds=1),
    )["recommendations"][0]["evidence_gaps"]


def test_manual_decision_fill_outcome_and_rejected_non_execution(store):
    b = bundle()
    store.import_fixture(b, now=NOW)
    for e in (event(b), event(b, "FILL"), event(b, "OUTCOME",
                                             related_execution_ids=("fixture-fill-1",))):
        store.record_event(e, now=NOW)
        store.record_event(e, now=NOW)
    item = store.review(b.snapshot.account_id, now=NOW)["recommendations"][0]
    assert len(item["events"]) == 3 and item["owner_decision"] == "APPROVED"
    assert item["execution_status"] == "FILLS_RECORDED"
    assert item["outcome"]["net_cash_flow"] == "-203"
    assert item["outcome"]["realized_profit"] is None
    other = b.model_dump(mode="json")
    other["snapshot"]["account_id"] = "fixture:declined"
    other = FixtureImport.model_validate(other)
    store.import_fixture(other, now=NOW)
    store.record_event(event(other, decision="REJECTED"), now=NOW)
    item = store.review(other.snapshot.account_id, now=NOW)["recommendations"][0]
    assert item["owner_decision"] == "REJECTED" and item["execution_status"] == "NOT_EXECUTED"


def test_account_scope_source_and_immutable_conflicts(store):
    b = bundle()
    store.import_fixture(b, now=NOW)
    with pytest.raises(ValueError, match="not found"):
        store.review("fixture:other", now=NOW)
    with pytest.raises(ValueError, match="not found"):
        store.record_event(event(b, account_id="fixture:other"), now=NOW)
    with pytest.raises(ValueError, match="provenance"):
        store.record_event(event(b, account_kind="PAPER"), now=NOW)
    with pytest.raises(ValueError, match="unknown"):
        store.record_event(event(b, "OUTCOME", related_execution_ids=("missing",)), now=NOW)
    raw = b.model_dump(mode="json")
    raw["snapshot"]["cash"] = "1"
    with pytest.raises(ValueError, match="Immutable"):
        store.import_fixture(FixtureImport.model_validate(raw), now=NOW)
    assert store.review(b.snapshot.account_id, now=NOW)["latest_snapshot"]["cash"] == "5000"
    e = event(b, "FILL")
    store.record_event(e, now=NOW)
    with pytest.raises(IntegrityError):
        store.record_event(event(b, "FILL"), now=NOW)


@pytest.mark.parametrize("origin", ["MANUAL_IMPORT", "BROKER_READ_ONLY"])
def test_domain_reusable_but_current_adapter_rejects_real_origin(store, origin):
    raw = bundle().model_dump(mode="json")
    raw["snapshot"].update(dataset=origin, account_id="real-account-reference")
    b = FixtureImport.model_validate(raw)
    assert analyze_portfolio(b.snapshot, now=NOW)["data_origin"] == origin
    with pytest.raises(ValueError, match="fixtures only"):
        store.import_fixture(b, now=NOW)


@pytest.mark.parametrize("field,value", [("cash", "NaN"), ("cash", "-1"),
                                        ("dataset", "PRODUCTION"), ("holdings", None)])
def test_invalid_snapshot_rejected(field, value):
    raw = bundle().snapshot.model_dump(mode="json")
    raw[field] = value
    with pytest.raises(ValidationError):
        AccountSnapshot.model_validate(raw)


def test_signal_identity_windows_and_future_are_checked(store):
    raw = bundle().model_dump(mode="json")
    bad = deepcopy(raw)
    bad["recommendations"][0]["signal"]["maximum_entry"] = "90"
    with pytest.raises(ValidationError):
        FixtureImport.model_validate(bad)
    raw["snapshot"]["observed_at"] = (NOW + timedelta(seconds=1)).isoformat()
    with pytest.raises(ValueError, match="future"):
        store.import_fixture(FixtureImport.model_validate(raw), now=NOW)


def test_fixture_flow_has_no_network_or_broker_write_capability(store, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("Network must not be used")
    monkeypatch.setattr("socket.socket.connect", forbidden)
    monkeypatch.setattr("httpx.Client.request", forbidden)
    b = bundle()
    store.import_fixture(b, now=NOW)
    store.record_event(event(b), now=NOW)
    assert not store.review(b.snapshot.account_id, now=NOW)["execution_authority"]
    assert not hasattr(store, "broker") and not hasattr(store, "submit_order")


def test_actual_recorded_fill_is_not_inferred_owner_approval(store):
    b = bundle()
    store.import_fixture(b, now=NOW)
    store.record_event(event(b, decision="APPROVED"), now=NOW)
    store.record_event(event(b, decision="REJECTED"), now=NOW)
    store.record_event(event(b, "FILL"), now=NOW)
    item = store.review(b.snapshot.account_id, now=NOW)["recommendations"][0]
    assert item["owner_decision"] == "AMBIGUOUS"
    assert item["execution_discrepancies"] == [
        "FILL_WITHOUT_UNAMBIGUOUS_PRIOR_OWNER_APPROVAL",
    ]
    assert not item["execution_authority"]


def test_future_event_and_foreign_execution_reference_rejected(store):
    b = bundle()
    store.import_fixture(b, now=NOW)
    with pytest.raises(ValueError, match="Future"):
        store.record_event(event(b, occurred_at=NOW + timedelta(seconds=1)), now=NOW)
    raw = b.model_dump(mode="json")
    raw["snapshot"]["account_id"] = "fixture:other"
    other = FixtureImport.model_validate(raw)
    store.import_fixture(other, now=NOW)
    store.record_event(event(other, "FILL"), now=NOW)
    with pytest.raises(ValueError, match="unknown"):
        store.record_event(event(b, "OUTCOME", related_execution_ids=("fixture-fill-1",)), now=NOW)


def test_new_snapshot_does_not_rewrite_historical_analysis(store):
    b = bundle()
    store.import_fixture(b, now=NOW)
    raw = b.model_dump(mode="json")
    raw["snapshot"].update(snapshot_id=str(uuid4()), cash="100",
                           observed_at=(NOW + timedelta(seconds=1)).isoformat())
    raw["recommendations"] = []
    store.import_fixture(FixtureImport.model_validate(raw), now=NOW + timedelta(seconds=1))
    report = store.review(b.snapshot.account_id, now=NOW + timedelta(seconds=1))
    assert report["latest_snapshot"]["cash"] == "100"
    assert report["recommendations"][0]["snapshot_id"] == str(b.snapshot.snapshot_id)
    assert "SNAPSHOT_SUPERSEDED" in report["recommendations"][0]["evidence_gaps"]


def test_cli_import_review_and_manual_event(tmp_path):
    script = Path(__file__).parents[1] / "scripts/account_review.py"
    base = [sys.executable, "-B", str(script), "--store", str(tmp_path / "cli.sqlite")]
    result = subprocess.run([*base, "import", str(EXAMPLE)], check=True,
                            capture_output=True, text=True)
    assert json.loads(result.stdout)["dataset"] == "FIXTURE"
    event_file = tmp_path / "event.json"
    event_file.write_text(event(bundle(), decision="NOT_EXECUTED").model_dump_json())
    subprocess.run([*base, "event", str(event_file)], check=True, capture_output=True, text=True)
    result = subprocess.run([*base, "review", bundle().snapshot.account_id], check=True,
                            capture_output=True, text=True)
    assert json.loads(result.stdout)["recommendations"][0]["owner_decision"] == "NOT_EXECUTED"


@pytest.mark.parametrize("buy_outside", [False, True])
def test_persisted_entry_window_does_not_expire_sell_exit(tmp_path, buy_outside):
    path = tmp_path / "lifecycle.sqlite"
    store = FixtureReviewStore(path)
    b = bundle()
    store.import_fixture(b, now=NOW)
    after_expiry = b.recommendations[0].signal.expires_at + timedelta(days=1)
    buy_at = after_expiry if buy_outside else NOW + timedelta(minutes=1)
    sell_at = after_expiry + timedelta(hours=1)
    trail = (
        event(b),
        event(b, "FILL", occurred_at=buy_at),
        event(b, "FILL", execution_id="fixture-sell-1", side="SELL", price="110",
              occurred_at=sell_at),
        event(b, "OUTCOME", occurred_at=sell_at + timedelta(minutes=1),
              related_execution_ids=("fixture-fill-1", "fixture-sell-1")),
    )
    for item in trail:
        store.record_event(item, now=sell_at + timedelta(minutes=2))
    store.close()
    store = FixtureReviewStore(path)
    result = store.review(b.snapshot.account_id, now=sell_at + timedelta(minutes=2))
    item = result["recommendations"][0]
    assert len(item["events"]) == 4
    assert item["window_status"] == "EXPIRED"
    assert item["execution_discrepancies"] == (
        ["FILL_OUTSIDE_SIGNAL_ENTRY_WINDOW"] if buy_outside else []
    )
    assert item["exit_policy_assessment"] == "UNAVAILABLE_NO_VERIFIED_EXIT_EVIDENCE"
    assert item["outcome"]["fill_count"] == 2
    assert item["outcome"]["net_cash_flow"] == "16"
    assert item["outcome"]["realized_profit"] is None
    assert not item["execution_authority"]
    store.close()
