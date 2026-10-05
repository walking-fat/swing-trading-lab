"""Read-only Paper execution-evidence ledger (W-15 / P-04): JSON plus a short text summary.

Usage (from backend/):

    python -m scripts.render_execution_evidence --start 2026-10-05 --end 2026-10-09 \
        --database-url "$DATABASE_URL"
    python -m scripts.render_execution_evidence --start 2026-10-05 --end 2026-10-09 \
        --psql-command "ssh -i KEY ubuntu@HOST \"sudo docker exec -i CONTAINER \
            sh -c 'psql -qAt -U \\$POSTGRES_USER -d \\$POSTGRES_DB'\"" \
        --output ../backups/w15-execution-evidence.json

The range selects plans by the America/New_York date of publication. ``--as-of``
(default: now) bounds every event read. Each query is a SELECT in a read-only
transaction (psql: BEGIN READ ONLY ... ROLLBACK). Daily bars, including bars after
2026-09-25, are read only for plans the Paper account actually traded and only to
reconcile execution (docs/21 section 2 holdout rule); the output holds per-plan
execution discrepancies and their distribution, never an aggregate strategy return.
Never sends mail and writes nothing except the optional ``--output`` file.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from scripts.render_weekly_digest import psql_runner, sqlalchemy_runner
from swing_trading_assistant.execution_evidence import (
    collect_execution_evidence,
    render_json,
    render_text,
)


def _date(value: str) -> date:
    return date.fromisoformat(value)


def _as_of(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise argparse.ArgumentTypeError("--as-of must carry a timezone, e.g. 2026-10-10T00:00Z")
    return parsed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--start", type=_date, required=True, help="First publication date")
    parser.add_argument("--end", type=_date, required=True, help="Last publication date")
    parser.add_argument("--as-of", type=_as_of, help="Evidence cutoff (default: now, UTC)")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--database-url")
    source.add_argument("--psql-command")
    parser.add_argument("--output", type=Path, help="Write the JSON here (text goes to stdout)")
    args = parser.parse_args(argv)
    if args.end < args.start:
        parser.error("--end precedes --start")
    as_of = args.as_of or datetime.now(UTC)
    cleanup: Any = None
    if args.database_url:
        run, cleanup = sqlalchemy_runner(args.database_url)
    else:
        run = psql_runner(args.psql_command)
    try:
        evidence = collect_execution_evidence(
            run, start_date=args.start, end_date=args.end, as_of=as_of,
        )
    finally:
        if cleanup is not None:
            connection, engine = cleanup
            connection.rollback()
            connection.close()
            engine.dispose()
    document = json.dumps(render_json(evidence), indent=2, sort_keys=True) + "\n"
    summary = render_text(evidence)
    if args.output:
        args.output.write_text(document)
        sys.stdout.write(summary)
    else:
        sys.stdout.write(document)
        sys.stderr.write(summary)
    return 0


if __name__ == "__main__":
    sys.exit(main())
