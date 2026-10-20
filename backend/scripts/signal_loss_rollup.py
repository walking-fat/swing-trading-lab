"""Compute and store the W-17 per-session signal-loss rollup (planner role).

Usage (from backend/, in the planner container):

    python -m scripts.signal_loss_rollup --session 2026-10-16
    python -m scripts.signal_loss_rollup --since 2026-09-10            # backfill to today
    python -m scripts.signal_loss_rollup --since 2026-09-10 --dry-run  # print, write nothing
    python -m scripts.signal_loss_rollup --since 2026-09-10 --dry-run \
        --psql-command "ssh ... psql -qAt ..."                         # read-only over psql

``--session`` and ``--since`` name signal sessions (America/New_York dates). Every
read is a SELECT; the only write is the append-only ``signal_loss_sessions`` row for
a session whose content differs from its latest stored row. ``--as-of`` (default:
now) bounds every event read. The planner runs the same computation after each cut
when ``SIGNAL_LOSS_ROLLUP_ENABLED`` is true (the default).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from scripts.render_weekly_digest import psql_runner
from swing_trading_assistant.signal_loss import (
    NEW_YORK,
    collect_signal_loss,
    persist_sessions,
    render_mail_block,
    session_record,
    session_runner,
)


def _date(value: str) -> date:
    return date.fromisoformat(value)


def _as_of(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise argparse.ArgumentTypeError("--as-of must carry a timezone, e.g. 2026-10-20T00:00Z")
    return parsed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sessions = parser.add_mutually_exclusive_group(required=True)
    sessions.add_argument("--session", type=_date, help="One signal session")
    sessions.add_argument("--since", type=_date, help="First signal session; last is as-of")
    parser.add_argument("--as-of", type=_as_of, help="Evidence cutoff (default: now, UTC)")
    parser.add_argument("--dry-run", action="store_true", help="Print the rows; write nothing")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--database-url", help="Default: the DATABASE_URL environment value")
    source.add_argument("--psql-command", help="Read-only transport; requires --dry-run")
    args = parser.parse_args(argv)
    computed_at = datetime.now(UTC)
    as_of = (args.as_of or computed_at).astimezone(UTC)
    if as_of > computed_at:
        parser.error("--as-of lies in the future")
    first = args.session or args.since
    last = args.session or as_of.astimezone(NEW_YORK).date()
    if last < first:
        parser.error("the signal session lies after --as-of")
    if args.psql_command:
        if not args.dry_run:
            parser.error("--psql-command is read-only and requires --dry-run")
        losses = collect_signal_loss(
            psql_runner(args.psql_command), first_session=first, last_session=last,
            as_of=as_of, ensure_sessions=(first,) if args.session else (),
        )
        written = 0
    else:
        url = args.database_url or os.environ.get("DATABASE_URL")
        if not url:
            parser.error("--database-url or DATABASE_URL is required")
        engine = create_engine(url, pool_pre_ping=True)
        try:
            factory = sessionmaker(bind=engine, expire_on_commit=False)
            with factory() as session:
                losses = collect_signal_loss(
                    session_runner(session), first_session=first, last_session=last,
                    as_of=as_of, ensure_sessions=(first,) if args.session else (),
                )
                written = 0
                if args.dry_run:
                    session.rollback()
                else:
                    written = persist_sessions(session, losses, computed_at=computed_at)
                    session.commit()
        finally:
            engine.dispose()
    records: list[dict[str, Any]] = [session_record(loss) for loss in losses]
    document = {
        "as_of": as_of.isoformat(), "computed_at": computed_at.isoformat(),
        "dry_run": args.dry_run, "sessions": len(records), "rows_written": written,
        "records": records,
    }
    sys.stdout.write(json.dumps(document, indent=2, sort_keys=True, default=str) + "\n")
    sys.stderr.write(render_mail_block(list(reversed(records))) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
