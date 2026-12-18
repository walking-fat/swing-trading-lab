"""Sanitized readiness checks with no provider side effects."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError

from swing_trading_assistant.config import Settings

ALEMBIC_HEAD = "0053_evaluation_only_evidence"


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


def llm_configuration(settings: Settings) -> dict[str, str]:
    """W-16: active LLM provider, model/effort per path and the canary; no secrets."""

    def route(path: Literal["advisor", "critique"], *, canary: bool = False) -> str:
        value = settings.llm_route(path, canary=canary)
        if value is None:
            return "disabled"
        return f"{value.provider}:{value.model}:{value.effort}"

    gate = settings.openai_research_enabled
    return {
        "anthropic": "configured" if gate and settings.anthropic_api_key else "disabled",
        "llm_provider": settings.llm_provider,
        "llm_advisor": route("advisor"),
        "llm_critique": route("critique"),
        "llm_canary_provider": (
            settings.llm_canary_provider
            if settings.llm_canary_provider and settings.llm_canary_disabled_reason is None
            else "disabled"
        ),
        "llm_canary_advisor": route("advisor", canary=True),
        "llm_canary_critique": route("critique", canary=True),
    }


def provider_configuration(settings: Settings) -> dict[str, str]:
    openai = (
        "configured"
        if settings.openai_research_enabled and settings.openai_api_key
        else "disabled"
    )
    if not settings.provider_connectivity_enabled:
        return {
            "massive": "disabled",
            "alpaca_paper": "disabled",
            "openai": openai,
            **llm_configuration(settings),
        }
    return {
        "massive": "configured" if settings.massive_api_key else "missing",
        "alpaca_paper": (
            "configured"
            if settings.alpaca_paper_api_key and settings.alpaca_paper_api_secret
            else "missing"
        ),
        "openai": openai,
        **llm_configuration(settings),
    }
