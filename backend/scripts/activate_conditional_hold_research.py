"""Explicit owner-only conditional-hold Paper experiment; preflight by default.

Run inside the deployed governor environment after release verification. This
does not submit orders, change safety settings, or confer Live authority.
"""

from __future__ import annotations

import argparse
import json
import os
import uuid
from dataclasses import asdict
from datetime import UTC, datetime

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from swing_trading_assistant.strategy.conditional_hold_activation import (
    activate_conditional_hold_research,
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--approval-reference", required=True)
    parser.add_argument("--expected-base-version", required=True)
    parser.add_argument("--expected-base-parameter-hash", required=True)
    parser.add_argument("--execute-owner-approved-paper-research", action="store_true")
    parser.add_argument("--preserve-existing-contracts", action="store_true")
    args = parser.parse_args()
    # The operator uses a non-execution role; configuration is never overridden.
    if any(
        os.environ.get(name, "false").lower() != "false"
        for name in (
            "LIVE_EXECUTION_ENABLED",
            "PAPER_ORDER_SUBMISSION_ENABLED",
        )
    ):
        print(json.dumps({"status": "FAILED_CLOSED", "reason": "UNSAFE_OPERATOR_ROLE"}))
        return 1
    engine = None
    try:
        application_name = os.environ.get(
            "SWING_ACTIVATION_APPLICATION_NAME", "swing-i-activation-" + uuid.uuid4().hex
        )
        if not application_name.startswith("swing-i-activation-") or len(application_name) != 51:
            raise ValueError("Invalid activation application identity")
        engine = create_engine(os.environ["DATABASE_URL"], connect_args={
            "connect_timeout": 5, "application_name": application_name,
            "options": "-c lock_timeout=5000 -c statement_timeout=10000 "
                       "-c idle_in_transaction_session_timeout=10000",
        })
        result = activate_conditional_hold_research(
            sessionmaker(bind=engine),
            now=datetime.now(UTC),
            approval_reference=args.approval_reference,
            expected_base_version=args.expected_base_version,
            expected_base_parameter_hash=args.expected_base_parameter_hash,
            execute=args.execute_owner_approved_paper_research,
            preserve_existing_contracts=args.preserve_existing_contracts,
        )
        print(json.dumps(asdict(result)))
        return 0 if result.status in {"COMPLETE", "READY", "IDLE"} else 2
    except Exception as error:
        # SQL/connection exception text may contain credentials: emit type only.
        print(json.dumps({"status": "FAILED_CLOSED", "error_type": type(error).__name__}))
        return 1
    finally:
        if engine is not None:
            engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
