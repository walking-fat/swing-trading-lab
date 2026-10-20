"""Database engine and transaction helpers."""

from collections.abc import Mapping
from typing import Any

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from swing_trading_assistant.config import Settings


def build_session_factory(
    settings: Settings, *, connect_args: Mapping[str, Any] | None = None
) -> sessionmaker[Session]:
    if connect_args is None:
        engine = create_engine(settings.database_url, pool_pre_ping=True)
    else:
        engine = create_engine(
            settings.database_url, pool_pre_ping=True, connect_args=dict(connect_args)
        )
    return sessionmaker(bind=engine, expire_on_commit=False)
