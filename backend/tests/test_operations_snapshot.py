"""Inventory must not turn diagnostics into authority or leak inspected secrets."""

import importlib.util
import json
from pathlib import Path
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location(
    "operations_snapshot", Path(__file__).parents[1] / "scripts/operations_snapshot.py"
)
assert SPEC and SPEC.loader
module = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(module)


def test_summary_redacts_arbitrary_values():
    raw = json.dumps(
        [
            {
                "Config": {
                    "Env": [
                        "TOKEN=private",
                        "LIVE_EXECUTION_ENABLED=private",
                        "PAPER_ORDER_SUBMISSION_ENABLED=true",
                    ],
                    "Labels": {"secret": "private"},
                },
                "State": {"Running": True, "OOMKilled": False},
                "Image": "sha256:" + "a" * 64,
                "RestartCount": 2,
            }
        ]
    )
    summary = module.container_summary(raw)
    assert "private" not in json.dumps(summary)
    assert summary["authority_gates"]["LIVE_EXECUTION_ENABLED"] == "unknown"
    assert summary["authority_gates"]["PAPER_ORDER_SUBMISSION_ENABLED"] == "true"


def test_failures_are_visible_without_raw_exception_text(tmp_path):
    with patch.object(module, "run", side_effect=OSError("private credential")):
        result = module.snapshot(tmp_path)
    assert result["collection_errors"]
    assert result["schema_heads"] == []
    assert "private credential" not in json.dumps(result)
    assert result["backup"] is None
    assert result["roles"]["worker"] is None


def test_commands_only_inspect_and_read_schema(tmp_path):
    calls = []

    def fake_run(*args):
        calls.append(args)
        if args[:2] == ("docker", "inspect"):
            return json.dumps([{"Config": {"Env": []}, "State": {}, "Image": "sha256:" + "a" * 64}])
        if args[:2] == ("docker", "exec"):
            return "BEGIN\nSET\n0035_exit_unsent_abandonment\nCOMMIT\n"
        return "active\n"

    with patch.object(module, "run", side_effect=fake_run):
        result = module.snapshot(tmp_path)
    assert result["schema_heads"] == ["0035_exit_unsent_abandonment"]
    assert all(
        args[:2] in (("docker", "inspect"), ("docker", "exec"), ("systemctl", "is-active"))
        for args in calls
    )
    sql = next(args[-1] for args in calls if args[:2] == ("docker", "exec"))
    assert sql.startswith("BEGIN READ ONLY; SET LOCAL statement_timeout=")
    assert "SELECT version_num FROM alembic_version" in sql
