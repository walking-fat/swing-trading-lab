"""Dry-run render of the T3 weekly digest. Never sends email or writes the outbox.

Usage (from backend/):

    # Against a database URL (read-only transaction):
    python -m scripts.render_weekly_digest --week 2026-W39 --database-url "$DATABASE_URL"

    # Against production through psql over SSH, without handling DB credentials.
    # Each query runs in its own BEGIN READ ONLY ... ROLLBACK block:
    python -m scripts.render_weekly_digest --week 2026-W39 \
        --psql-command "ssh -i KEY ubuntu@HOST \"sudo docker exec -i CONTAINER \
            sh -c 'psql -qAt -U \\$POSTGRES_USER -d \\$POSTGRES_DB'\"" \
        --output ../backups/t3-digest-preview.txt

The same SQL text used by the notifier is sent unchanged; ``:name`` binds are
supplied as psql variables holding quoted literals.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections.abc import Mapping
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from swing_trading_assistant.weekly_digest import (
    QueryRunner,
    collect_digest_facts,
    render_weekly_digest,
    slot_for_week,
)

_NAME = re.compile(r"^[a-z_]{1,32}$")


def _literal(value: object) -> str:
    if isinstance(value, datetime):
        rendered = value.astimezone(UTC).isoformat()
    elif isinstance(value, date):
        rendered = value.isoformat()
    else:
        rendered = str(value)
    if "\n" in rendered or "\\" in rendered:
        raise ValueError("Unsupported bind value for psql transport.")
    return "'" + rendered.replace("'", "''") + "'"


def psql_runner(command: str) -> QueryRunner:
    def run(sql: str, params: Mapping[str, Any]) -> list[dict[str, Any]]:
        lines = ["\\set ON_ERROR_STOP on"]
        for name, value in params.items():
            if not _NAME.fullmatch(name):
                raise ValueError("Unsupported bind name.")
            # psql \set: a quoted argument whose '' escapes a quote -> value is 'literal'.
            lines.append(f"\\set {name} '" + _literal(value).replace("'", "''") + "'")
        lines += [
            "BEGIN READ ONLY;",
            f"SELECT coalesce(jsonb_agg(q), '[]'::jsonb) FROM ({sql.strip()}) q;",
            "ROLLBACK;",
        ]
        result = subprocess.run(
            command, input="\n".join(lines) + "\n", shell=True, check=True,
            capture_output=True, text=True, timeout=120,
        )
        output = [line for line in result.stdout.splitlines() if line.strip()]
        rows = json.loads(output[-1], parse_float=Decimal)
        if not isinstance(rows, list):
            raise ValueError("Unexpected psql output.")
        return rows

    return run


def sqlalchemy_runner(url: str) -> tuple[QueryRunner, Any]:
    from sqlalchemy import create_engine, text

    engine = create_engine(url)
    connection = engine.connect()
    connection.exec_driver_sql("SET TRANSACTION READ ONLY")

    def run(sql: str, params: Mapping[str, Any]) -> list[dict[str, Any]]:
        return [dict(row) for row in connection.execute(text(sql), dict(params)).mappings()]

    return run, (connection, engine)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--week", required=True, help="ISO week, e.g. 2026-W39")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--database-url")
    source.add_argument("--psql-command")
    parser.add_argument("--incident-log", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    match = re.fullmatch(r"(\d{4})-W(\d{2})", args.week)
    if match is None:
        parser.error("--week must look like 2026-W39")
    slot = slot_for_week(int(match.group(1)), int(match.group(2)))
    cleanup: Any = None
    if args.database_url:
        run, cleanup = sqlalchemy_runner(args.database_url)
    else:
        run = psql_runner(args.psql_command)
    try:
        facts = collect_digest_facts(
            run, slot=slot, incident_log=args.incident_log, generated_at=datetime.now(UTC),
        )
    finally:
        if cleanup is not None:
            connection, engine = cleanup
            connection.rollback()
            connection.close()
            engine.dispose()
    subject, body = render_weekly_digest(facts)
    text_out = f"Subject: {subject}\n\n{body}\n"
    if args.output:
        args.output.write_text(text_out)
    else:
        sys.stdout.write(text_out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
