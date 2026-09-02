"""Minimal private API surface for health and readiness checks."""

from fastapi import FastAPI

from swing_trading_assistant.config import Settings

app = FastAPI(title="Swing Trading Assistant", version="0.1.0")


@app.get("/health/live")
def live() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/health/ready")
def ready() -> dict[str, object]:
    settings = Settings.from_env()
    return {
        "status": "ready",
        "environment": settings.app_env,
        "provider_connectivity_enabled": settings.provider_connectivity_enabled,
        "paper_order_submission_enabled": settings.paper_order_submission_enabled,
        "live_execution_enabled": settings.live_execution_enabled,
    }
