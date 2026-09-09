"""Export only the UI schema; requires no database, credentials or running service."""

import json
import sys

from swing_trading_assistant.ui_api.app import app

if __name__ == "__main__":
    json.dump(app.openapi(), sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")
