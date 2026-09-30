"""The printed health line must stay under journald's LineMax and still replay the same."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from test_cloud_healthcheck import _diagnostic

from scripts.cloud_health_alert import JOURNAL_DIAGNOSTIC_LIMIT, journal_report, run
from scripts.cloud_healthcheck import classify

NOW = datetime(2042, 1, 2, 3, tzinfo=UTC)
JOURNALD_LINE_MAX = 48 * 1024


def _busy_diagnostics(count: int) -> list[dict[str, object]]:
    reasons = ("SLOW_CACHE_HIT", "BOUND_SLOW_TTL", "COLLECTION_COMPLETE", "TRADE_STALE")
    return [
        _diagnostic(reason=reasons[i % len(reasons)], symbol=f"S{i % 40}",
                    elapsed_ms=float(i), cycle_id=f"c6d8aaf4-43f0-45c5-a2ef-{i + 1:012x}",
                    source_checked_at="2042-01-02T03:00:00+00:00",
                    source_expires_at="2042-01-02T03:04:00+00:00",
                    source_refreshed_at="2042-01-02T02:59:00+00:00",
                    remaining_ms=123456.789, headroom_ms=45000.0)
        for i in range(count)
    ]


def _auth_error(i: int) -> dict[str, object]:
    return _diagnostic(reason="HTTP_ERROR", http_status=401, provider="alpaca_paper",
                       stage="market_validation", elapsed_ms=float(i),
                       cycle_id=f"d6d8aaf4-43f0-45c5-a2ef-{i + 1:012x}")


def test_journal_report_keeps_auth_errors_and_counts_the_rest() -> None:
    records = [*_busy_diagnostics(10), _auth_error(0), "junk"]
    printed = journal_report({"status": "healthy", "execution_diagnostics": records})
    assert printed["execution_diagnostics"] == [records[10]]
    summary = printed["execution_diagnostics_summary"]
    assert summary["count"] == 12
    assert summary["by_reason"]["HTTP_ERROR"] == 1 and summary["by_reason"]["INVALID"] == 1
    assert sum(summary["by_reason"].values()) == 12


def test_journal_report_caps_auth_errors_and_leaves_other_shapes_alone() -> None:
    errors = [_auth_error(i) for i in range(JOURNAL_DIAGNOSTIC_LIMIT + 5)]
    printed = journal_report({"execution_diagnostics": errors})
    assert printed["execution_diagnostics"] == errors[-JOURNAL_DIAGNOSTIC_LIMIT:]
    assert journal_report({"status": "healthy"}) == {"status": "healthy"}


def test_printed_line_classifies_like_the_full_report() -> None:
    report = {"checks": {}, "failed": [],
              "execution_diagnostics": [*_busy_diagnostics(50), _auth_error(0)]}
    assert classify(journal_report(report), now=NOW) == classify(report, now=NOW)
    quiet = {"checks": {}, "failed": [], "execution_diagnostics": _busy_diagnostics(50)}
    assert classify(journal_report(quiet), now=NOW) == classify(quiet, now=NOW)


def test_run_prints_a_line_under_journald_line_max(tmp_path: Path) -> None:
    env_file = tmp_path / ".env.notification"
    env_file.write_text("NOTIFICATION_EMAIL_ENABLED=false\n")
    diagnostics = _busy_diagnostics(128)
    unbounded = json.dumps({"health": {"execution_diagnostics": diagnostics}})
    assert len(unbounded) > JOURNALD_LINE_MAX  # The shape that used to split.

    output, _ = run(
        env_file=env_file, state_file=tmp_path / "state" / "s.json",
        event_file=tmp_path / "state" / "e.jsonl", now=NOW + timedelta(seconds=30),
        collect=lambda: {"status": "healthy", "checks": {}, "failed": [], "conditions": [],
                         "execution_diagnostics": diagnostics},
        deliver=lambda *_: None, ping=lambda _: None,
    )
    line = json.dumps(output, sort_keys=True)
    assert len(line.encode()) < JOURNALD_LINE_MAX // 4
    assert output["health"]["execution_diagnostics"] == []
    assert output["health"]["execution_diagnostics_summary"]["count"] == 128
    retained = (tmp_path / "state" / "execution-diagnostics.jsonl").read_text().splitlines()
    assert len(retained) == 128  # Full records are still kept on disk.
