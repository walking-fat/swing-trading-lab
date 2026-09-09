"""UI projections cannot invent freshness, eligibility, or an empty account/cohort."""

from datetime import UTC, date, datetime, timedelta
from uuid import UUID

import pytest
from pydantic import ValidationError

from swing_trading_assistant.opportunities import EntryWindow, Opportunity, OpportunitySnapshot
from swing_trading_assistant.ui_api.contracts import (
    UiGuidanceView,
    UiOpportunitiesView,
    build_guidance_view,
    build_opportunities_view,
)

NOW = datetime(2026, 9, 8, 15, tzinfo=UTC)


def _opportunity(status="WINDOW_OPEN_PRICE_UNCHECKED"):
    return Opportunity(
        rank=1, symbol="MSFT", evaluation_id=UUID(int=1), source_decision_hash="a" * 64,
        source_input_hash="b" * 64, signal_session=date(2026, 9, 4),
        strategy_id="champion_trend_pullback", strategy_version="research-shallow-pullback-v1",
        parameter_hash="c" * 64, signal_status="ACCEPTED", rationale="Conditional research.",
        entry_trigger="400.00", maximum_entry="405.00", initial_stop="392.00",
        pullback_low="394.00", fixed_signal_atr14="6.00", exit_guidance="Partial exit at 1.5R.",
        valid_from=datetime(2026, 9, 8, 13, 45, tzinfo=UTC),
        expires_at=datetime(2026, 9, 9, 19, 45, tzinfo=UTC),
        entry_windows=(
            EntryWindow(opens_at=datetime(2026, 9, 8, 13, 45, tzinfo=UTC),
                        closes_at=datetime(2026, 9, 8, 19, 45, tzinfo=UTC)),
            EntryWindow(opens_at=datetime(2026, 9, 9, 13, 45, tzinfo=UTC),
                        closes_at=datetime(2026, 9, 9, 19, 45, tzinfo=UTC)),
        ),
        entry_status=status,
    )


def _snapshot(items=(), status="AVAILABLE"):
    return OpportunitySnapshot(
        generated_at=NOW, status=status, reasons=(), signal_session=date(2026, 9, 4),
        strategy_id="champion_trend_pullback", strategy_version="research-shallow-pullback-v1",
        evaluated_symbols=100, items=items,
    )


def test_real_guidance_explicitly_has_no_assessment_or_recommendations():
    body = build_guidance_view(now=NOW).model_dump(mode="json")
    assert body["availability"] == "NOT_ASSESSED"
    assert body["assessed_at"] is None and body["policy_version"] is None
    assert body["items"] == [] and body["execution_authority"] is False
    for alteration in ({"availability": "AVAILABLE"}, {"items": [{"action": "BUY"}]},
                       {"assessed_at": NOW}, {"execution_authority": True}):
        with pytest.raises(ValidationError):
            UiGuidanceView.model_validate({**body, **alteration})


def test_projection_keeps_prices_exact_and_signal_distinct_from_live_price_or_paper():
    source = _snapshot((_opportunity(),))
    result = build_opportunities_view(source, now=NOW)
    assert result.availability == "AVAILABLE" and result.active_total == 1
    assert result.source_checked_at == NOW and result.source_as_of is None
    assert result.freshness == "UNKNOWN" and result.latest_price_verified is False
    item = result.items[0]
    assert item.entry_trigger == "400.00" and item.maximum_entry == "405.00"
    assert item.price_check == "NOT_CHECKED" and item.market_observation is None
    assert item.entry_windows == source.items[0].entry_windows
    assert item.exit_guidance == "Partial exit at 1.5R."
    assert item.real_account_action == "NOT_ASSESSED" and item.execution_authority is False
    assert item.action == "RESEARCH" and item.research_only is True
    assert "paper_plan" not in item.model_dump()


@pytest.mark.parametrize("state,expected", [
    ("UPCOMING", 1), ("WINDOW_OPEN_PRICE_UNCHECKED", 1), ("BETWEEN_SESSIONS", 1),
    ("EXPIRED", 0), ("UNVERIFIED", 0),
])
def test_expired_and_unverified_items_do_not_inflate_active_opportunities(state, expected):
    result = build_opportunities_view(_snapshot((_opportunity(state),)), now=NOW)
    assert result.total == 1 and result.active_total == expected
    assert result.items[0].entry_status == state


@pytest.mark.parametrize("source", [None, _snapshot(status="UNVERIFIED")])
def test_unknown_evidence_is_not_a_verified_empty_list(source):
    result = build_opportunities_view(source, now=NOW)
    assert result.availability == "UNAVAILABLE"
    assert result.total is None and result.active_total is None
    assert result.evaluated_symbols is None and result.source_checked_at is None
    assert result.items == ()
    with pytest.raises(ValidationError):
        UiOpportunitiesView.model_validate({**result.model_dump(), "total": 0})


def test_complete_no_signal_population_can_be_empty_without_claiming_live_prices():
    result = build_opportunities_view(_snapshot(), now=NOW)
    assert result.availability == "EMPTY" and result.total == 0
    assert result.evaluated_symbols == 100
    assert result.latest_price_verified is False


@pytest.mark.parametrize("offset", [-1, 1, 86400])
def test_cached_or_future_source_cannot_be_relabelled_as_new_evidence(offset):
    result = build_opportunities_view(_snapshot((_opportunity(),)),
                                      now=NOW + timedelta(seconds=offset))
    assert result.availability == "UNAVAILABLE"
    assert result.reason_codes == ("SIGNAL_SOURCE_REQUIRES_REEVALUATION",)


def test_unknown_extra_fields_and_naive_timestamps_are_rejected():
    body = build_opportunities_view(_snapshot(), now=NOW).model_dump()
    for change in ({"private_token": "must-not-appear"}, {"generated_at": NOW.replace(tzinfo=None)},
                   {"total": 1}, {"active_total": 1}, {"execution_authority": True}):
        with pytest.raises(ValidationError):
            UiOpportunitiesView.model_validate({**body, **change})


def test_json_contract_roundtrip_and_schema_preserve_readonly_authority():
    model = build_opportunities_view(_snapshot((_opportunity(),)), now=NOW)
    assert UiOpportunitiesView.model_validate_json(model.model_dump_json()) == model
    schema = UiOpportunitiesView.model_json_schema()
    assert schema["additionalProperties"] is False
    assert schema["properties"]["execution_authority"]["const"] is False
