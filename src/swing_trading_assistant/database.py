"""Database engine and transaction helpers."""

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from swing_trading_assistant.config import Settings


def build_session_factory(settings: Settings) -> sessionmaker[Session]:
    engine = create_engine(settings.database_url, pool_pre_ping=True)
    return sessionmaker(bind=engine, expire_on_commit=False)
