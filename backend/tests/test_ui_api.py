from datetime import UTC, datetime
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import SQLAlchemyError

from swing_trading_assistant.opportunities import OpportunitySnapshot
from swing_trading_assistant.ui_api.app import app


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("UI_LOCAL_DEVELOPMENT", "true")
    return TestClient(app)


def test_ui_service_is_disabled_by_default(monkeypatch):
    monkeypatch.delenv("UI_LOCAL_DEVELOPMENT", raising=False)
    response = TestClient(app).get("/api/v1/guidance")
    assert response.status_code == 503
    assert response.headers["cache-control"] == "private, no-store"


def test_guidance_is_not_assessed_and_never_actionable(client):
    response = client.get("/api/v1/guidance")
    assert response.status_code == 200
    assert response.json()["availability"] == "NOT_ASSESSED"
    assert response.json()["items"] == []
    assert response.json()["execution_authority"] is False
    assert response.headers["cache-control"] == "private, no-store"


@pytest.mark.parametrize("path", ["/review/strategy", "/advisor/latest", "/docs", "/openapi.json"])
def test_operational_routes_are_not_exposed(client, path):
    assert client.get(path).status_code == 404


@pytest.mark.parametrize("method", ["post", "put", "patch", "delete"])
def test_ui_rejects_mutations(client, method):
    assert getattr(client, method)("/api/v1/opportunities").status_code == 405


def test_unavailable_is_not_an_empty_cohort_and_errors_are_sanitized(client):
    for result in (None, SQLAlchemyError("secret database diagnostic")):
        with patch("swing_trading_assistant.ui_api.routes.PostgresOpportunityRepository.latest",
                   **({"side_effect": result} if isinstance(result, Exception)
                      else {"return_value": result})):
            response = client.get("/api/v1/opportunities")
        assert response.status_code == 503
        assert response.json()["availability"] == "UNAVAILABLE"
        assert response.json()["total"] is None
        assert "secret" not in response.text
        assert response.headers["cache-control"] == "private, no-store"


def test_route_evaluates_and_projects_the_same_cutoff(client):
    def latest(*, now):
        assert now.tzinfo == UTC
        assert abs((datetime.now(UTC) - now).total_seconds()) < 5
        return OpportunitySnapshot(generated_at=now, status="AVAILABLE", reasons=(),
                                   evaluated_symbols=100, items=())

    with patch("swing_trading_assistant.ui_api.routes.PostgresOpportunityRepository.latest",
               side_effect=latest):
        response = client.get("/api/v1/opportunities")
    assert response.status_code == 200
    body = response.json()
    assert body["availability"] == "EMPTY"
    assert body["total"] == 0
    assert body["source_checked_at"] == body["generated_at"]


def test_openapi_contains_only_current_read_contracts():
    schema = app.openapi()
    assert set(schema["paths"]) == {
        "/api/v1/guidance", "/api/v1/opportunities",
        "/api/v1/positions", "/api/v1/positions/{position_id}",
        "/api/v1/analyses/latest", "/api/v1/daily-reviews",
        "/api/v1/daily-reviews/{session_date}",
        "/api/v1/strategy", "/api/v1/system", "/api/v1/session", "/api/v1/funnel",
    }
    assert all(set(path) == {"get"} for path in schema["paths"].values())
    assert "503" in schema["paths"]["/api/v1/opportunities"]["get"]["responses"]



def test_position_routes_keep_freshness_and_sanitize_source_errors(client):
    from test_ui_positions import NOW, checkpoint, item

    from swing_trading_assistant.ui_api.positions import project_positions

    view = project_positions(checkpoint(), [item()], [], {}, now=NOW)
    with patch("swing_trading_assistant.ui_api.positions.PostgresPositionsRepository.latest",
               return_value=view):
        assert client.get("/api/v1/positions").status_code == 200
        detail = client.get(f"/api/v1/positions/{view.items[0].position_id}")
        assert detail.json()["freshness"] == "FRESH"
        assert detail.json()["fresh_until"] == view.fresh_until.isoformat().replace("+00:00", "Z")
        missing = client.get("/api/v1/positions/00000000-0000-0000-0000-000000000099")
        assert missing.status_code == 404
    with patch("swing_trading_assistant.ui_api.positions.PostgresPositionsRepository.latest",
               side_effect=SQLAlchemyError("secret connection detail")):
        failed = client.get("/api/v1/positions")
        assert failed.status_code == 503 and "secret" not in failed.text
        assert failed.headers["cache-control"] == "private, no-store"
