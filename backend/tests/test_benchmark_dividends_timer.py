"""W-01a host timer: ``--through auto``, the research cap on backfill/validate,
the host job (``cloud_dividends``), its health signal and the systemd units."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from scripts import cloud_dividends, cloud_healthcheck
from scripts.benchmark_dividends import _parse, last_completed_session, run
from swing_trading_assistant.ingestion.dividends import DIVIDEND_HISTORY_CAP
from swing_trading_assistant.scorecard import slot_for_send_month

ROOT = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 11, 2, 11, 0, tzinfo=UTC)  # the November slot day, before 08:00 PT


@pytest.mark.parametrize(("now", "expected"), [
    (datetime(2026, 11, 2, 11, 0, tzinfo=UTC), date(2026, 10, 30)),   # Mon before open -> Fri
    (datetime(2026, 10, 30, 19, 59, tzinfo=UTC), date(2026, 10, 29)),  # 15:59 ET: not closed
    (datetime(2026, 10, 30, 20, 0, tzinfo=UTC), date(2026, 10, 30)),   # 16:00 ET: closed
    (datetime(2026, 9, 8, 3, 0, tzinfo=UTC), date(2026, 9, 4)),        # Labor Day weekend
    (datetime(2027, 1, 1, 12, 0, tzinfo=UTC), date(2026, 12, 31)),     # holiday
])
def test_last_completed_session(now: datetime, expected: date) -> None:
    assert last_completed_session(now) == expected


def test_last_completed_session_needs_an_aware_clock() -> None:
    with pytest.raises(ValueError):
        last_completed_session(datetime(2026, 11, 2, 11, 0))


def test_refresh_through_auto_resolves_and_iso_dates_pass_through() -> None:
    auto = _parse(["refresh", "--source", "massive", "--through", "auto"], NOW)
    assert auto.through == date(2026, 10, 30)
    fixed = _parse(["refresh", "--source", "massive", "--through", "2026-10-15"], NOW)
    assert fixed.through == date(2026, 10, 15)
    # refresh is the live-scorecard path: dates past the research cap are allowed here.
    assert fixed.through > DIVIDEND_HISTORY_CAP


@pytest.mark.parametrize("command", ["backfill", "validate"])
def test_backfill_and_validate_refuse_an_end_after_the_research_cap(
    command: str, capsys: pytest.CaptureFixture[str],
) -> None:
    base = [command, "--source", "massive", "--start", "2021-09-29"]
    assert _parse(base, NOW).end == DIVIDEND_HISTORY_CAP
    assert _parse([*base, "--end", "2026-09-25"], NOW).end == DIVIDEND_HISTORY_CAP
    with pytest.raises(SystemExit) as refused:
        _parse([*base, "--end", "2026-09-26"], NOW)
    assert refused.value.code == 2
    assert "after the research cap 2026-09-25" in capsys.readouterr().err


def test_run_refuses_a_late_end_before_touching_the_database() -> None:
    with pytest.raises(SystemExit) as refused:
        run(["--database-url", "postgresql+psycopg://unused/unused", "validate",
             "--source", "massive", "--start", "2021-09-29", "--end", "2026-10-30"], now=NOW)
    assert refused.value.code == 2


# ---------------------------------------------------------------------------
# Host job


def _runner(outcomes: dict[str, tuple[int, str]]):
    calls: list[Sequence[str]] = []

    def runner(arguments: Sequence[str]) -> tuple[int, str]:
        calls.append(arguments)
        return outcomes[arguments[0]]

    return runner, calls


def test_job_runs_refresh_then_validate_with_the_timer_arguments() -> None:
    ok = (0, json.dumps({"passed": True}))
    runner, calls = _runner({"refresh": ok, "validate": ok})
    result = cloud_dividends.run_job(runner=runner, now=NOW)
    assert [list(c) for c in calls] == [
        ["refresh", "--source", "massive", "--through", "auto"],
        ["validate", "--source", "massive", "--start", "2021-09-29"],
    ]
    assert result["passed"] is True
    assert result["started_at"] == NOW.isoformat()


@pytest.mark.parametrize("refresh", [
    (1, json.dumps({"passed": False, "stored": "nothing stored (a check failed)"})),
    (0, "not json"),
    (0, json.dumps({"passed": False})),
    (124, ""),
])
def test_job_fails_when_either_command_fails_and_still_runs_validate(
    refresh: tuple[int, str],
) -> None:
    runner, calls = _runner({"refresh": refresh, "validate": (0, json.dumps({"passed": True}))})
    result = cloud_dividends.run_job(runner=runner, now=NOW)
    assert len(calls) == 2
    assert result["passed"] is False
    assert result["commands"]["refresh"]["passed"] is False
    assert result["commands"]["validate"]["passed"] is True


def test_report_files_are_stable_private_and_bounded(tmp_path: Path) -> None:
    directory = tmp_path / "dividends"
    ok = (0, json.dumps({"passed": True}))
    runner, _ = _runner({"refresh": ok, "validate": ok})
    unrelated = tmp_path / "keep.json"
    for day in range(1, 6):
        result = cloud_dividends.run_job(runner=runner, now=NOW + timedelta(days=day))
        path = cloud_dividends.write_report(result, directory=directory, keep=3)
    (directory / "notes.txt").write_text("kept")
    unrelated.write_text("{}")
    names = sorted(p.name for p in directory.iterdir())
    assert names == ["dividends-20261105T110000Z.json", "dividends-20261106T110000Z.json",
                     "dividends-20261107T110000Z.json", "notes.txt"]
    assert path.name == "dividends-20261107T110000Z.json"
    assert json.loads(path.read_text())["passed"] is True
    assert path.stat().st_mode & 0o777 == 0o600
    assert directory.stat().st_mode & 0o777 == 0o700


def test_main_exit_code_follows_the_job(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(cloud_dividends, "REPORT_DIRECTORY", tmp_path)
    for passed, code in ((True, 0), (False, 1)):
        result = {"started_at": NOW.isoformat(), "passed": passed,
                  "commands": {"refresh": {"exit_code": 0}, "validate": {"exit_code": 0}}}
        monkeypatch.setattr(cloud_dividends, "run_job", lambda result=result: result)
        monkeypatch.setattr(cloud_dividends, "write_report",
                            lambda result, directory=tmp_path: tmp_path / "x.json")
        assert cloud_dividends.main() == code


# ---------------------------------------------------------------------------
# Health signal (degraded only: weekly digest, never a page)


def _report(directory: Path, name: str, *, passed: bool, age: timedelta, now: float) -> None:
    directory.mkdir(exist_ok=True)
    path = directory / name
    path.write_text(json.dumps({"passed": passed}))
    os.utime(path, (now - age.total_seconds(), now - age.total_seconds()))


def test_dividend_freshness(tmp_path: Path) -> None:
    now = NOW.timestamp()
    fresh = cloud_healthcheck._benchmark_dividends_fresh
    assert fresh(directory=tmp_path / "missing", now=now) is False
    directory = tmp_path / "dividends"
    _report(directory, "dividends-20261020T110000Z.json", passed=True, age=timedelta(days=13),
            now=now)
    assert fresh(directory=directory, now=now) is True
    assert fresh(directory=directory, now=now + timedelta(days=9).total_seconds()) is False
    _report(directory, "dividends-20261101T110000Z.json", passed=False, age=timedelta(days=1),
            now=now)
    assert fresh(directory=directory, now=now) is False  # newest run failed
    (directory / "dividends-20261101T110000Z.json").write_text("{broken")
    assert fresh(directory=directory, now=now) is False


def test_stale_dividends_are_a_degraded_condition_only() -> None:
    conditions = cloud_healthcheck.classify(
        {"checks": {"benchmark_dividends_fresh": False}}, now=NOW)
    stale = [c for c in conditions if c["key"] == "benchmark_dividends_stale"]
    assert stale and stale[0]["severity"] == cloud_healthcheck.SEVERITY_DEGRADED
    assert not [c for c in cloud_healthcheck.classify(
        {"checks": {"benchmark_dividends_fresh": True}}, now=NOW)
        if c["key"] == "benchmark_dividends_stale"]


def test_report_directory_matches_between_job_and_health_check() -> None:
    assert cloud_dividends.REPORT_DIRECTORY == cloud_healthcheck.DIVIDEND_REPORT_DIRECTORY
    assert cloud_dividends.REPORT_PATTERN.pattern == (
        cloud_healthcheck.DIVIDEND_REPORT_PATTERN.pattern)


# ---------------------------------------------------------------------------
# systemd units


def test_dividend_units_run_the_host_job_as_the_backup_user() -> None:
    service = (ROOT / "deploy/systemd/swing-dividends.service").read_text()
    assert "Type=oneshot" in service
    assert "User=ubuntu" in service
    assert "UMask=0077" in service
    assert "Requires=docker.service" in service
    assert ("ExecStart=/usr/bin/python3 "
            "/opt/swing-trading-assistant/backend/scripts/cloud_dividends.py") in service
    timer = (ROOT / "deploy/systemd/swing-dividends.timer").read_text()
    assert "Unit=swing-dividends.service" in timer
    assert "Persistent=true" in timer
    assert "WantedBy=timers.target" in timer


def test_timer_runs_before_every_scorecard_slot_outside_market_hours() -> None:
    timer = (ROOT / "deploy/systemd/swing-dividends.timer").read_text()
    calendars = re.findall(r"^OnCalendar=\*-\*-(\d\d)\.\.(\d\d) (\d\d):(\d\d):00 UTC$",
                           timer, flags=re.MULTILINE)
    assert len(calendars) == 2
    days = {d for first, last, _, _ in calendars for d in range(int(first), int(last) + 1)}
    hour, minute = int(calendars[0][2]), int(calendars[0][3])
    assert all((int(h), int(m)) == (hour, minute) for _, _, h, m in calendars)
    delay = re.search(r"^RandomizedDelaySec=(\d+)$", timer, flags=re.MULTILINE)
    latest = timedelta(hours=hour, minutes=minute, seconds=int(delay.group(1)) if delay else 0)
    for year in (2026, 2027):
        for month in range(1, 13):
            slot = slot_for_send_month(year, month).scheduled_at
            run_at = datetime(slot.year, slot.month, slot.day, tzinfo=UTC) + latest
            assert slot.day in days
            assert run_at + timedelta(hours=1) < slot  # an hour of headroom
            new_york = run_at.astimezone(cloud_healthcheck._NEW_YORK)
            assert new_york.hour < 9  # before the 09:30 ET open
    # The last days of every month run too (early warning before the slot).
    assert {25, 26, 27, 28}.issubset(days)
    # Passing runs are at most 18 days apart; the health check allows 21.
    gap = 25 - max(d for d in days if d < 25)
    assert timedelta(days=gap) < cloud_healthcheck.DIVIDEND_REPORT_MAX_AGE
