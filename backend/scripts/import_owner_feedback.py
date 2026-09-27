"""Import explicitly user-confirmed incremental fills; no broker or mail calls."""

from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime
from pathlib import Path

from swing_trading_assistant.config import Settings
from swing_trading_assistant.database import build_session_factory
from swing_trading_assistant.owner_opportunities import ManualFeedback, import_feedback


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path, help="JSON array of user-confirmed events")
    args = parser.parse_args()
    payload = json.loads(args.file.read_text())
    if not isinstance(payload, list) or not 1 <= len(payload) <= 1000:
        raise ValueError("expected 1–1000 feedback events")
    events = [ManualFeedback.model_validate(item) for item in payload]
    factory = build_session_factory(Settings.from_env())
    with factory.begin() as session:
        count = sum(import_feedback(session, event, now=datetime.now(UTC)) for event in events)
    print(f"Imported {count} new user-attested events; no broker state verified.")


if __name__ == "__main__":
    main()
