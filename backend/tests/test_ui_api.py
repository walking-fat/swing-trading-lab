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
        with patch("swing_trading_assistant.ui_api.routes.latest_signal_opportunities",
                   **({"side_effect": result} if isinstance(result, Exception)
                      else {"return_value": result})):
            response = client.get("/api/v1/opportunities")
        assert response.status_code == 503
        assert response.json()["availability"] == "UNAVAILABLE"
        assert response.json()["total"] is None
        assert "secret" not in response.text
        assert response.headers["cache-control"] == "private, no-store"


def test_route_evaluates_and_projects_the_same_cutoff(client):
    def latest(settings, *, now):
        assert now.tzinfo == UTC
        assert abs((datetime.now(UTC) - now).total_seconds()) < 5
        return OpportunitySnapshot(generated_at=now, status="AVAILABLE", reasons=(),
                                   evaluated_symbols=100, items=())

    with patch("swing_trading_assistant.ui_api.routes.latest_signal_opportunities",
               side_effect=latest):
        response = client.get("/api/v1/opportunities")
    assert response.status_code == 200
    body = response.json()
    assert body["availability"] == "EMPTY"
    assert body["total"] == 0
    assert body["source_checked_at"] == body["generated_at"]


def test_openapi_contains_only_current_read_contracts():
    schema = app.openapi()
    assert set(schema["paths"]) == {"/api/v1/guidance", "/api/v1/opportunities"}
    assert all(set(path) == {"get"} for path in schema["paths"].values())
    assert "503" in schema["paths"]["/api/v1/opportunities"]["get"]["responses"]
