"""Sanitized readiness checks with no provider side effects."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError

from swing_trading_assistant.config import Settings

ALEMBIC_HEAD = "0014_shadow_candidate_outcomes"


@dataclass(frozen=True, slots=True)
class DatabaseReadiness:
    status: str
    revision: str


def check_database(settings: Settings) -> DatabaseReadiness:
    engine = create_engine(
        settings.database_url,
        pool_pre_ping=True,
        connect_args={"connect_timeout": 3},
    )
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
            revision = connection.execute(
                text("SELECT version_num FROM alembic_version")
            ).scalar_one_or_none()
    except SQLAlchemyError:
        return DatabaseReadiness("unavailable", "unknown")
    finally:
        engine.dispose()
    if revision != ALEMBIC_HEAD:
        return DatabaseReadiness("migration_required", str(revision or "none"))
    return DatabaseReadiness("ready", revision)


def provider_configuration(settings: Settings) -> dict[str, str]:
    if not settings.provider_connectivity_enabled:
        return {
            "massive": "disabled",
            "alpaca_paper": "disabled",
            "openai": (
                "configured"
                if settings.openai_research_enabled and settings.openai_api_key
                else "disabled"
            ),
        }
    return {
        "massive": "configured" if settings.massive_api_key else "missing",
        "alpaca_paper": (
            "configured"
            if settings.alpaca_paper_api_key and settings.alpaca_paper_api_secret
            else "missing"
        ),
        "openai": (
            "configured"
            if settings.openai_research_enabled and settings.openai_api_key
            else "disabled"
        ),
    }
