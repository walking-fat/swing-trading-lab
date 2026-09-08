"""Signal research delivery must not borrow Paper or real-account authority."""

from datetime import UTC, datetime
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy.exc import SQLAlchemyError

from swing_trading_assistant.api import app
from swing_trading_assistant.notifier import render_advisor_email, render_strategy_activation_email
from swing_trading_assistant.opportunities import OpportunitySnapshot


def _snapshot(status="AVAILABLE"):
    return OpportunitySnapshot(
        generated_at=datetime(2026, 9, 8, 15, tzinfo=UTC), status=status,
        reasons=() if status == "AVAILABLE" else ("SIGNAL_EVIDENCE_UNAVAILABLE",),
        evaluated_symbols=100 if status == "AVAILABLE" else 0, items=(),
    )


def test_opportunity_api_needs_no_advisor_or_paper_positions():
    with patch("swing_trading_assistant.api.latest_signal_opportunities",
               return_value=_snapshot()), patch(
        "swing_trading_assistant.api.latest_recommendation_review"
    ) as paper:
        response = TestClient(app).get("/review/opportunities")
    assert response.status_code == 200
    body = response.json()["opportunities"]
    assert body["evaluated_symbols"] == 100
    assert body["execution_authority"] is False
    assert body["real_account_action"] == "NOT_ASSESSED"
    assert body["latest_price_verified"] is False
    paper.assert_not_called()


def test_opportunity_api_missing_incomplete_and_database_failure_are_bounded():
    client = TestClient(app)
    with patch("swing_trading_assistant.api.latest_signal_opportunities", return_value=None):
        assert client.get("/review/opportunities").status_code == 404
    with patch("swing_trading_assistant.api.latest_signal_opportunities",
               return_value=_snapshot("UNVERIFIED")):
        response = client.get("/review/opportunities")
    assert response.status_code == 503
    assert response.json()["opportunities"]["items"] == []
    with patch("swing_trading_assistant.api.latest_signal_opportunities",
               side_effect=SQLAlchemyError("private database detail")):
        response = client.get("/review/opportunities")
    assert response.status_code == 503
    assert "private database detail" not in response.text


def test_signal_section_survives_missing_paper_recommendations_in_email():
    row = {
        "signal_session": "2026-09-04", "strategy_id": "champion_trend_pullback",
        "strategy_version": "1.3.0", "model": "test", "prompt_version": "test",
        "input_tokens": 0, "output_tokens": 0, "report": {},
    }
    _, body = render_advisor_email(row, signal_opportunities=_snapshot())
    assert "SIGNAL OPPORTUNITIES — CONDITIONAL RESEARCH ONLY" in body
    assert "Independent of Paper fills/holdings" in body
    assert "No qualifying setups" in body
    assert "No real-money BUY is endorsed" in body
    assert len(body) <= 4000


def test_owner_research_email_never_claims_qualified_promotion():
    subject, body, priority = render_strategy_activation_email({
        "action": "EXPERIMENTAL", "version": "research-shallow-pullback-v1",
        "prior_version": "1.3.0", "reason_codes": ["OWNER_APPROVED_PAPER_RESEARCH"],
        "paper_authority": True, "occurred_at": "2026-09-08T15:00:00Z",
    })
    assert "experimental" in subject
    assert "not a qualified promotion" in body
    assert "Real-account authority: DISABLED" in body
    assert priority == "P2"
