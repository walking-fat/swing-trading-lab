"""Local fixture import -> persisted account review -> manual event trail.

This entry point accepts synthetic inputs only, never production credentials.
"""

from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime
from pathlib import Path

from swing_trading_assistant.account_review import FixtureImport, FixtureReviewStore, ReviewEvent


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--store", required=True, type=Path, help="Local fixture .sqlite file")
    commands = parser.add_subparsers(dest="command", required=True)
    importer = commands.add_parser("import")
    importer.add_argument("file", type=Path)
    event = commands.add_parser("event")
    event.add_argument("file", type=Path)
    review = commands.add_parser("review")
    review.add_argument("account")
    args = parser.parse_args()
    store = FixtureReviewStore(args.store)
    try:
        now = datetime.now(UTC)
        if args.command == "import":
            bundle = FixtureImport.model_validate_json(args.file.read_text())
            store.import_fixture(bundle, now=now)
            account = bundle.snapshot.account_id
        elif args.command == "event":
            item = ReviewEvent.model_validate_json(args.file.read_text())
            store.record_event(item, now=now)
            account = item.account_id
        else:
            account = args.account
        print(json.dumps(store.review(account, now=now), indent=2))
    finally:
        store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
