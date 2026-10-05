#!/usr/bin/env python3
"""Write .release/sessions.json for `accept_window.py --next-session` (read-only).

Reads the stored market calendar (`market_sessions`, written by the planner from Alpaca
`GET /v2/calendar`, source alpaca/alpaca-v2) over SSH inside a READ ONLY transaction and
emits rows ``{"date", "open", "close"}`` in America/New_York local time, from the deploy
day through deploy+10 days. No orders, no writes.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _common  # noqa: E402

QUERY = (
    "BEGIN READ ONLY; "
    "SELECT json_agg(json_build_object("
    "'date', session_date::text, "
    "'open', to_char(open_at AT TIME ZONE 'America/New_York', 'HH24:MI'), "
    "'close', to_char(close_at AT TIME ZONE 'America/New_York', 'HH24:MI')) "
    "ORDER BY session_date) FROM market_sessions "
    "WHERE session_date BETWEEN DATE '{start}' AND DATE '{end}' "
    "AND source = 'alpaca' AND calendar_version = 'alpaca-v2'; COMMIT;"
)


def rows_from_psql(output: str) -> list[dict]:
    for line in output.splitlines():
        line = line.strip()
        if line.startswith("["):
            rows = json.loads(line)
            if isinstance(rows, list) and rows:
                return rows
    raise ValueError("no market_sessions rows in range")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--deploy-date", type=date.fromisoformat, required=True,
                        help="deploy day (UTC date, YYYY-MM-DD)")
    parser.add_argument("--days", type=int, default=10)
    parser.add_argument("--out", type=Path, default=_common.REPO / ".release" / "sessions.json")
    args = parser.parse_args(argv)
    end = args.deploy_date + timedelta(days=args.days)
    sql = QUERY.format(start=args.deploy_date.isoformat(), end=end.isoformat())
    output = _common.ssh("docker exec swing-trading-assistant-postgres-1 psql -X -U swing "
                         f"-d swing -At -c \"{sql}\"")
    rows = rows_from_psql(output)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(rows, indent=1) + "\n")
    print(f"wrote {len(rows)} sessions {rows[0]['date']}..{rows[-1]['date']} to {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
