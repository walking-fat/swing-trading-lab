"""Minimal private API surface for health and readiness checks."""

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from swing_trading_assistant.advisor import latest_advisor_report
from swing_trading_assistant.config import Settings
from swing_trading_assistant.readiness import check_database, provider_configuration

app = FastAPI(title="Swing Trading Assistant", version="0.1.0")
settings = Settings.from_env()


@app.get("/health/live")
def live() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/health/ready", response_model=None)
def ready() -> JSONResponse:
    database = check_database(settings)
    body = {
        "status": "ready" if database.status == "ready" else "not_ready",
        "environment": settings.app_env,
        "database": {"status": database.status, "revision": database.revision},
        "providers": provider_configuration(settings),
        "provider_connectivity_enabled": settings.provider_connectivity_enabled,
        "paper_order_submission_enabled": settings.paper_order_submission_enabled,
        "live_execution_enabled": settings.live_execution_enabled,
    }
    return JSONResponse(body, status_code=200 if database.status == "ready" else 503)


@app.get("/advisor/latest", response_model=None)
def advisor_latest() -> JSONResponse:
    report = latest_advisor_report(settings)
    if report is None:
        return JSONResponse({"status": "not_available"}, status_code=404)
    return JSONResponse({"status": "available", "advisor_report": report})
