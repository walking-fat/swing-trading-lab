"""Check UI projections against DATABASE_URL using read-only, time-bounded connections."""

import json
import os
from datetime import UTC, datetime

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from swing_trading_assistant.opportunities import PostgresOpportunityRepository
from swing_trading_assistant.ui_api.context import PostgresContextRepository, read_funnel
from swing_trading_assistant.ui_api.contracts import build_opportunities_view
from swing_trading_assistant.ui_api.positions import PostgresPositionsRepository
from swing_trading_assistant.ui_api.reports import PostgresReportsRepository


def main() -> int:
    engine = create_engine(
        os.environ["DATABASE_URL"],
        connect_args={"options": "-c default_transaction_read_only=on -c statement_timeout=5000"},
    )
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    now = datetime.now(UTC)
    failed = False
    try:
        with engine.connect() as connection:
            assert connection.scalar(text("SHOW transaction_read_only")) == "on"
            revision = connection.scalar(text("SELECT version_num FROM alembic_version"))
            marks = connection.scalars(
                text("""
                SELECT column_name FROM information_schema.columns
                WHERE table_schema='public' AND table_name='paper_position_snapshot_items'
                  AND column_name IN ('current_price', 'market_value') ORDER BY column_name
            """)
            ).all()
            print(
                json.dumps(
                    {
                        "resource": "database",
                        "revision": revision,
                        "read_only": True,
                        "mark_columns": marks,
                    }
                )
            )
        context = PostgresContextRepository(factory)
        checks = (
            ("positions", lambda: PostgresPositionsRepository(factory).latest(now=now)),
            (
                "opportunities",
                lambda: build_opportunities_view(
                    PostgresOpportunityRepository(factory).latest(now=now), now=now
                ),
            ),
            (
                "reports",
                lambda: PostgresReportsRepository(factory).read(now=now, limit=20, detail=True),
            ),
            ("strategy", lambda: context.strategy(now=now)),
            ("system", lambda: context.system(now=now)),
            ("funnel", lambda: read_funnel(factory, now=now)),
        )
        fields = {
            "availability",
            "freshness",
            "observed_at",
            "reconciliation",
            "total",
            "attention_total",
            "reason_codes",
            "signal_session",
            "session_date",
            "version",
            "action",
            "assessment_status",
            "assessment_as_of",
            "alert_total",
            "evaluated",
            "qualified",
            "saved_plan_symbols",
            "entry_order_symbols",
            "filled_symbols",
            "execution_authority",
        }
        for name, read in checks:
            try:
                view = read()
                result = view.model_dump(mode="json", include=fields)
                if name == "reports":
                    result["visible_sessions"] = len(view.items)
                    result["latest_session"] = (
                        str(view.items[0].session_date) if view.items else None
                    )
                    result["has_next_page"] = view.next_cursor is not None
                if name == "system":
                    result["sources"] = [source.model_dump(mode="json") for source in view.sources]
                failed |= result.get("availability") == "UNAVAILABLE"
                print(json.dumps({"resource": name, **result}))
            except Exception as error:
                failed = True
                print(json.dumps({"resource": name, "error_type": type(error).__name__}))
    finally:
        engine.dispose()
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
