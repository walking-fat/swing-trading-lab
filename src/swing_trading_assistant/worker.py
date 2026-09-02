"""Worker process entry point; scheduled job claiming follows in M1."""

import json
import time

from swing_trading_assistant.config import Settings


def main() -> None:
    settings = Settings.from_env()
    print(
        json.dumps(
            {
                "event": "worker_started",
                "environment": settings.app_env,
                "provider_connectivity_enabled": settings.provider_connectivity_enabled,
                "paper_order_submission_enabled": settings.paper_order_submission_enabled,
            },
            sort_keys=True,
        ),
        flush=True,
    )
    while True:
        time.sleep(30)


if __name__ == "__main__":
    main()
