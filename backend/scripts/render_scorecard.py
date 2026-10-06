"""On-demand / dry-run render of the T3c Paper benchmark scorecard. Never sends email.

Usage (from backend/):

    python -m scripts.render_scorecard --database-url "$DATABASE_URL"
    python -m scripts.render_scorecard --month 2026-09 --psql-command "ssh ... psql -qAt ..." \
        --output ../backups/t3c-scorecard-preview.txt

Without ``--month`` the windows end at the last completed session before now
(month-to-date = the current month). Every query runs read-only.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from scripts.render_weekly_digest import psql_runner, sqlalchemy_runner
from swing_trading_assistant.scorecard import collect_scorecard_facts, render_scorecard_email


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--month", help="Reported month YYYY-MM (default: month to date)")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--database-url")
    source.add_argument("--psql-command")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--dividend-source", choices=("massive", "yahoo"),
                        default=os.environ.get("BENCHMARK_DIVIDEND_SOURCE") or None,
                        help="stored dividend source for total-return benchmarks "
                             "(default: BENCHMARK_DIVIDEND_SOURCE; unset = UNKNOWN)")
    args = parser.parse_args(argv)
    if args.month and not re.fullmatch(r"\d{4}-\d{2}", args.month):
        parser.error("--month must look like 2026-09")
    now = datetime.now(UTC)
    cleanup: Any = None
    if args.database_url:
        run, cleanup = sqlalchemy_runner(args.database_url)
    else:
        run = psql_runner(args.psql_command)
    try:
        facts = collect_scorecard_facts(run, month_end=now, generated_at=now, month=args.month,
                                        dividend_source=args.dividend_source)
    finally:
        if cleanup is not None:
            connection, engine = cleanup
            connection.rollback()
            connection.close()
            engine.dispose()
    last = facts.windows[0].end if facts.windows else None
    month = args.month or (f"{last.year}-{last.month:02d}" if last else now.strftime("%Y-%m"))
    subject, body = render_scorecard_email(facts, month=month)
    text_out = f"Subject: {subject}\n\n{body}\n"
    if args.output:
        args.output.write_text(text_out)
    else:
        sys.stdout.write(text_out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
