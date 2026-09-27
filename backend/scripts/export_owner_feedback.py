"""Export separate advice and user-attested execution streams for later evaluation."""

import json

from sqlalchemy import text

from swing_trading_assistant.config import Settings
from swing_trading_assistant.database import build_session_factory


def main() -> None:
    factory = build_session_factory(Settings.from_env())
    with factory() as session, session.begin():
        session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        advice = [
            dict(row)
            for row in session.execute(
                text(
                    "SELECT id, source, created_at FROM owner_reference_allocations "
                    "ORDER BY created_at,id"
                )
            ).mappings()
        ]
        actual = [
            dict(row)
            for row in session.execute(
                text(
                    "SELECT allocation_id, payload, recorded_at FROM owner_manual_feedback "
                    "ORDER BY recorded_at,id"
                )
            ).mappings()
        ]
    print(
        json.dumps(
            {
                "schema_version": "owner-evaluation-streams-v1",
                "advice_only": advice,
                "user_attested_actual": actual,
                "hypothetical_simulation": [],
                "broker_verified": False,
                "returns_computed": False,
                "benchmark_contract": {
                    "symbols": ["SPY", "QQQ"],
                    "start": "first user-confirmed BUY fill timestamp, not recommendation time",
                    "flows": "match actual allocated cash and fees; idle balance stays cash",
                    "prices": "same-time executable prices, identical corporate-action basis",
                    "end": "common valuation timestamp; require marks for all remaining quantities",
                    "unknown": "missing fills/costs/marks/benchmark prices prohibit total return",
                    "separation": "simulated outcomes never replace user-confirmed actual fills",
                },
            },
            default=str,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
