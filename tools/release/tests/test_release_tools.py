"""Offline tests for tools/release. No network: ssh is monkeypatched; git runs in a temp repo."""
from __future__ import annotations

import io
import json
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))

import _common  # noqa: E402
import accept_window  # noqa: E402
import capture_baseline  # noqa: E402
import check_release_gate  # noqa: E402
import classify_change  # noqa: E402
import freeze_release  # noqa: E402
import review_brief  # noqa: E402
import stage_release  # noqa: E402


def health(status="healthy", **extra):
    payload = {"incident_status": status, "health": {"status": status, "failed": [],
                                                     "warnings": [], "checks": {}}}
    payload["health"].update(extra)
    return payload


class ClassifyTests(unittest.TestCase):
    def tier(self, *files):
        return classify_change.classify(list(files))

    def test_docs_only_is_t0(self):
        r = self.tier("docs/18-execution-plan.md", "README.md", ".claude/skills/x/SKILL.md",
                      "tools/release/classify_change.py", "backend/docs/setup/x.md")
        self.assertEqual(r["tier"], "T0")
        self.assertEqual(r["required_reviewers"], 0)

    def test_non_trading_is_t1(self):
        r = self.tier("docs/a.md", "backend/src/swing_trading_assistant/notifier.py",
                      "backend/scripts/cloud_healthcheck.py", "Makefile")
        self.assertEqual(r["tier"], "T1")
        self.assertEqual(r["required_reviewers"], 1)
        self.assertEqual(r["files_by_tier"]["T0"], ["docs/a.md"])

    def test_trading_path_is_t2(self):
        for path in ("backend/src/swing_trading_assistant/worker.py",
                     "backend/src/swing_trading_assistant/execution/orders.py",
                     "backend/src/swing_trading_assistant/strategy/deep/x.py",
                     "backend/src/swing_trading_assistant/governor.py",
                     "backend/src/swing_trading_assistant/brokers/alpaca.py",
                     "backend/src/swing_trading_assistant/persistence/models.py",
                     "backend/src/swing_trading_assistant/paper_account_policy.py",
                     "backend/migrations/versions/0037_x.py", "compose.cloud-paper.yaml",
                     "compose.yaml", "deploy/mixed-contract/contract.md"):
            with self.subTest(path=path):
                r = self.tier("docs/a.md", path)
                self.assertEqual(r["tier"], "T2")
                self.assertEqual(r["required_reviewers"], 2)

    def test_dependency_files_are_t2(self):
        for path in ("backend/pyproject.toml", "backend/Dockerfile", "backend/requirements.lock",
                     "backend/requirements-dev.lock", "backend/requirements-build.lock"):
            with self.subTest(path=path):
                r = self.tier(path)
                self.assertEqual(r["tier"], "T2")
                self.assertEqual(r["required_reviewers"], 2)
        for path in ("backend/requirements.txt", "backend/sub/requirements.lock",
                     "backend/.running-freeze.txt"):
            with self.subTest(path=path):
                self.assertEqual(self.tier(path)["tier"], "T1")

    def test_near_misses_stay_t1(self):
        for path in ("backend/src/swing_trading_assistant/worker_helpers.py",
                     "backend/tests/test_worker.py", "tools/skills/x/scripts/a.py",
                     "backend/src/swing_trading_assistant/execution_diagnostics.py",
                     "subdir/compose.yaml"):
            with self.subTest(path=path):
                self.assertEqual(self.tier(path)["tier"], "T1")

    def test_empty_is_t0(self):
        self.assertEqual(self.tier()["tier"], "T0")


RAW = """@@@markers
.worker-revision\t4b8391c662ec2447482219b4b7a4c3b8fab744a3
.api-revision\t8657398bfad277d48d9d60de2f212855eba04d2e
@@@containers
/swing-trading-assistant-worker-1\tworker\tsha256:aa\te81ed87\trunning
/swing-trading-assistant-postgres-1\tpostgres\tsha256:bb\t<no value>\trunning
@@@schema
0036_owner_opportunities
@@@timers
swing-healthcheck.timer loaded active waiting Swing health timer
@@@env
abc123  -
@@@health
""" + json.dumps({"__REALTIME_TIMESTAMP": "1759036902000000", "_PID": "1",
                  "MESSAGE": json.dumps(health())})


def split_entries(payload: dict, ts: float, pid: str, size: int = 1000) -> list[str]:
    """Journal entries as journald writes a line longer than LineMax: byte fragments."""
    raw = json.dumps(payload, ensure_ascii=False).encode()
    out = []
    for i in range(0, len(raw), size):
        chunk = raw[i:i + size]
        try:
            message: object = chunk.decode()
        except UnicodeDecodeError:
            message = list(chunk)  # journald's encoding of a non-UTF-8 field
        out.append(json.dumps({"__REALTIME_TIMESTAMP": str(int(ts * 1e6)), "_PID": pid,
                               "MESSAGE": message}))
    return out


def big_health(status="healthy"):
    return health(status, protection_status="all_protected",
                  events=[{"note": f"événement-{i}-" + "é" * 20} for i in range(400)])


class BaselineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.out = Path(self.tmp.name) / "baseline.json"
        self.calls = []
        self.orig = _common.ssh
        self.addCleanup(setattr, _common, "ssh", self.orig)

    def fake(self, marker_output):
        def ssh(cmd, timeout=60):
            self.calls.append(cmd)
            if cmd == capture_baseline.MARKERS_CMD:
                return marker_output
            return RAW
        _common.ssh = ssh

    def test_parse(self):
        snap = capture_baseline.parse(RAW)
        self.assertEqual(snap["markers"]["worker"], "4b8391c662ec2447482219b4b7a4c3b8fab744a3")
        self.assertEqual(snap["containers"]["worker"]["revision_label"], "e81ed87")
        self.assertEqual(snap["containers"]["postgres"]["revision_label"], "")
        self.assertEqual(snap["schema_revision"], "0036_owner_opportunities")
        self.assertEqual(snap["timers"]["swing-healthcheck.timer"]["active"], "active")
        self.assertEqual(snap["health"]["status"], "healthy")
        self.assertEqual(snap["env_sha256"], "abc123")
        self.assertEqual(snap["health"]["line_time"], "2025-09-28T05:21:42+00:00")

    def test_parse_rejoins_split_health_payload(self):
        head = RAW.split("@@@health")[0]
        lines = (split_entries(health("degraded"), 1.0, "7")
                 + [json.dumps({"__REALTIME_TIMESTAMP": "2000000", "_PID": "1",
                                "MESSAGE": "Starting healthcheck"})]
                 + split_entries(big_health(), 2.0, "9"))
        self.assertGreater(len(lines), 5)
        snap = capture_baseline.parse(head + "@@@health\n" + "\n".join(lines))
        self.assertEqual(snap["health"]["status"], "healthy")
        self.assertEqual(snap["health"]["failed"], [])

    def test_parse_truncated_payload_is_missing(self):
        head = RAW.split("@@@health")[0]
        lines = split_entries(big_health(), 2.0, "9")[:-1]
        snap = capture_baseline.parse(head + "@@@health\n" + "\n".join(lines))
        self.assertEqual(snap["health"]["status"], "missing")

    def test_cache_reused_when_markers_unchanged(self):
        self.fake(".worker-revision\t4b8391c662ec2447482219b4b7a4c3b8fab744a3\n"
                  ".api-revision\t8657398bfad277d48d9d60de2f212855eba04d2e\n")
        first, cached = capture_baseline.capture(self.out, use_cache=True)
        self.assertFalse(cached)
        second, cached = capture_baseline.capture(self.out, use_cache=True)
        self.assertTrue(cached)
        self.assertEqual(first, second)
        self.assertEqual(len(self.calls), 2)  # full capture + marker probe only

    def test_cache_refreshed_when_markers_change(self):
        self.fake(".worker-revision\tdeadbeef\n")
        capture_baseline.capture(self.out, use_cache=False)
        _, cached = capture_baseline.capture(self.out, use_cache=True)
        self.assertFalse(cached)


class AcceptWindowTests(unittest.TestCase):
    def setUp(self):
        self.orig = _common.ssh
        self.addCleanup(setattr, _common, "ssh", self.orig)

    def install(self, statuses, start=1000.0, step=60.0):
        entries = [json.dumps({"__REALTIME_TIMESTAMP": str(int((start + step * (i + 1)) * 1e6)),
                               "MESSAGE": json.dumps(health(s, protection_status="all_protected"))})
                   for i, s in enumerate(statuses)]
        entries.append(json.dumps({"__REALTIME_TIMESTAMP": "1", "MESSAGE": "Finished unit"}))
        _common.ssh = lambda cmd, timeout=60: "\n".join(entries)
        clock = {"t": start}
        return (lambda: clock["t"]), (lambda s: clock.__setitem__("t", clock["t"] + s))

    def test_continuous_healthy_accepted(self):
        now, sleep = self.install(["healthy"] * 5)
        result = accept_window.run(5, 60, 150, clock=now, sleep=sleep)
        self.assertTrue(result["accepted"], result)
        self.assertEqual(result["samples"], 5)
        self.assertEqual(result["protection_reconciliation"], {"health.protection_status": "all_protected"})

    def test_unhealthy_rejected(self):
        now, sleep = self.install(["healthy", "degraded", "healthy"])
        result = accept_window.run(5, 60, 150, clock=now, sleep=sleep)
        self.assertFalse(result["accepted"])
        self.assertIn("unhealthy sample", result["reasons"])

    def test_gap_rejected(self):
        now, sleep = self.install(["healthy"] * 2, step=200)
        result = accept_window.run(5, 60, 150, clock=now, sleep=sleep)
        self.assertFalse(result["accepted"])

    def test_split_payloads_rejoined_per_pid(self):
        start = 1000.0
        entries = []
        for i in range(5):
            entries += split_entries(big_health(), start + 60 * (i + 1), str(100 + i))
        # A run whose last fragment was lost must not bleed into the next run.
        entries[:0] = split_entries(big_health("degraded"), start + 1, "99")[:-1]
        _common.ssh = lambda cmd, timeout=60: "\n".join(entries)
        clock = {"t": start}
        result = accept_window.run(5, 60, 150, clock=lambda: clock["t"],
                                   sleep=lambda s: clock.__setitem__("t", clock["t"] + s))
        self.assertTrue(result["accepted"], result)
        self.assertEqual(result["samples"], 5)
        self.assertEqual(result["protection_reconciliation"], {"health.protection_status": "all_protected"})

    def test_find_keys(self):
        found = accept_window.find_keys({"a": {"reconciliation_ok": True, "x": 1},
                                         "unprotected_positions": []})
        self.assertEqual(found, {"a.reconciliation_ok": True, "unprotected_positions": []})


LEGACY_WINDOW_OUTPUT = (
    '{\n  "accepted": true,\n  "reasons": [],\n  "samples": 5,\n  "max_gap_seconds": 60.0,\n'
    '  "unhealthy": [],\n  "last_status": "healthy",\n  "last_warnings": [],\n'
    '  "protection_reconciliation": {\n    "health.protection_status": "all_protected"\n  }\n}\n'
)


def at(text: str) -> float:
    return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


# Alpaca /v2/calendar rows, frozen: 2026-10-05/06 are ordinary Monday/Tuesday sessions;
# 2026-11-26 (Thanksgiving) is absent and 2026-11-27 closes early at 13:00.
CALENDAR = [
    {"date": "2026-10-02", "open": "09:30", "close": "16:00"},
    {"date": "2026-10-05", "open": "09:30", "close": "16:00"},
    {"date": "2026-10-06", "open": "09:30", "close": "16:00"},
    {"date": "2026-11-25", "open": "09:30", "close": "16:00"},
    {"date": "2026-11-27", "open": "09:30", "close": "13:00"},
    {"date": "2026-11-30", "open": "09:30", "close": "16:00"},
]


def session_health(status="healthy", **extra):
    fields = {"protection_status": "all_protected", "session_open": True,
              "worker_cycle_failed_recent": 0, "worker_cycle_failed_consecutive": 0, **extra}
    payload = health(status, **fields)
    payload["open_incidents"] = []
    return payload


def worker_page():
    payload = session_health("unhealthy", worker_cycle_failed_recent=4,
                             worker_cycle_failed_consecutive=4,
                             conditions=[{"key": "worker_cycle_failed", "severity": "critical"}])
    payload["open_incidents"] = ["worker_cycle_failed"]
    payload["notification_action"] = "P1_EMAIL_SENT"
    return payload


class NextSessionTests(unittest.TestCase):
    """Fixtures only: fake journal, fake clock, frozen calendar; the host is never touched."""

    DEPLOY = at("2026-10-03T20:00:00Z")           # Saturday evening UTC
    OPEN = at("2026-10-05T13:30:00Z")             # Monday 09:30 ET
    CLOSE = at("2026-10-05T20:00:00Z")            # Monday 16:00 ET

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.calendar = self.write_calendar(CALENDAR)
        # The wall clock must never be consulted in next-session mode.
        patcher = mock.patch.object(accept_window.time, "time",
                                    side_effect=AssertionError("wall clock used"))
        patcher.start()
        self.addCleanup(patcher.stop)

    def write_calendar(self, rows, name="sessions.json"):
        path = Path(self.tmp.name) / name
        path.write_text(json.dumps(rows))
        return path

    def journal(self, entries, start):
        """fetch(since) that only returns samples already written at the fake clock time."""
        clock = {"t": start}
        calls = []

        def fetch(since):
            calls.append(since)
            return [(t, p) for t, p in entries if since <= t <= clock["t"]]

        def sleep(seconds):
            clock["t"] += seconds
        return (lambda: clock["t"]), sleep, fetch, calls

    def scenario(self, session_until=None, failure_at=None, deploy=None, open_at=None,
                 close_at=None):
        deploy = self.DEPLOY if deploy is None else deploy
        open_at = self.OPEN if open_at is None else open_at
        close_at = self.CLOSE if close_at is None else close_at
        entries = [(deploy + 60 * (i + 1), health("healthy", protection_status="all_protected"))
                   for i in range(5)]
        t = open_at + 60
        while t <= (close_at if session_until is None else session_until):
            entries.append((t, worker_page() if failure_at is not None and t == failure_at
                            else session_health()))
            t += 60
        return entries

    def run_mode(self, entries, deploy=None, calendar=None, sleep_hook=None):
        deploy = self.DEPLOY if deploy is None else deploy
        clock, sleep, fetch, calls = self.journal(entries, deploy)
        if sleep_hook is not None:
            inner = sleep

            def sleep(seconds):  # noqa: F811
                inner(seconds)
                sleep_hook(clock())
        result = accept_window.run_next_session(
            5, 60, 150, calendar or self.calendar, deployed_at=deploy,
            clock=clock, sleep=sleep, fetch=fetch, log=mock.Mock())
        return result, clock, calls

    def test_healthy_window_then_worker_failure_in_session_fails(self):
        failure_at = self.OPEN + 40 * 60
        result, clock, _ = self.run_mode(self.scenario(failure_at=failure_at))
        self.assertEqual(result["outcome"], "FAILED")
        self.assertFalse(result["accepted"])
        self.assertTrue(result["window"]["accepted"], result["window"])
        self.assertIn("worker_cycle_failed page at 2026-10-05T14:10:00Z", result["reasons"])
        self.assertIn("critical sample at 2026-10-05T14:10:00Z (unhealthy)", result["reasons"])
        self.assertEqual(result["session"]["worker_cycle_failed_pages"], ["2026-10-05T14:10:00Z"])
        self.assertLess(clock(), failure_at + 120)  # stopped sampling right after the page
        self.assertEqual(result["protection_reconciliation"],
                         {"health.protection_status": "all_protected"})
        # The same fixture without the failure is the accepted baseline.
        result, clock, _ = self.run_mode(self.scenario())
        self.assertEqual(result["outcome"], "ACCEPTED")
        self.assertTrue(result["accepted"])
        self.assertEqual(result["reasons"], [])
        self.assertEqual(result["calendar"]["sessions"], ["2026-10-05"])
        self.assertEqual(result["session"]["coverage"][0]["samples"], 390)
        self.assertTrue(result["session"]["coverage"][0]["complete"])
        self.assertEqual(result["last_status"], "healthy")

    def test_partial_session_coverage_is_pending(self):
        result, _, _ = self.run_mode(self.scenario(session_until=self.OPEN + 2 * 3600))
        self.assertEqual(result["outcome"], "PENDING")
        self.assertFalse(result["accepted"])
        self.assertTrue(result["window"]["accepted"])
        self.assertEqual(len(result["reasons"]), 1)
        self.assertRegex(result["reasons"][0], r"^sample gap \d+s > 150s in session 2026-10-05$")
        self.assertFalse(result["session"]["coverage"][0]["complete"])

    def test_interrupted_sampling_is_pending(self):
        def interrupt(now):
            if now > self.OPEN + 3600:
                raise KeyboardInterrupt
        result, _, _ = self.run_mode(self.scenario(), sleep_hook=interrupt)
        self.assertEqual(result["outcome"], "PENDING")
        self.assertIn("sampling stopped early", result["reasons"])
        self.assertIn("session 2026-10-05 not observed to its close", result["reasons"])
        self.assertTrue(result["session"]["stopped_early"])

    def test_unknown_calendar_is_pending_without_sampling(self):
        stale = self.write_calendar(CALENDAR[:1], "stale.json")
        result, _, calls = self.run_mode(self.scenario(), calendar=stale)
        self.assertEqual(result["outcome"], "PENDING")
        self.assertEqual(calls, [])
        self.assertRegex(result["reasons"][0], r"^calendar unknown: calendar has no full session")
        self.assertIsNone(result["window"])
        broken = self.write_calendar([{"date": "2026-10-05", "open": "09:30"}], "broken.json")
        result, _, _ = self.run_mode(self.scenario(), calendar=broken)
        self.assertRegex(result["reasons"][0], r"^calendar unknown: invalid calendar row")
        result, _, _ = self.run_mode(self.scenario(), calendar=Path(self.tmp.name) / "missing.json")
        self.assertEqual(result["outcome"], "PENDING")

    def test_session_open_never_reported_is_pending(self):
        entries = [(t, health(p["health"]["status"], protection_status="all_protected"))
                   for t, p in self.scenario()]
        result, _, _ = self.run_mode(entries)
        self.assertEqual(result["outcome"], "PENDING")
        self.assertEqual(result["reasons"], ["no sample reported session_open=true"])

    def test_failed_window_fails_before_the_session(self):
        entries = self.scenario()
        entries[2] = (entries[2][0], health("degraded"))
        result, clock, _ = self.run_mode(entries)
        self.assertEqual(result["outcome"], "FAILED")
        self.assertEqual(result["reasons"][0], "window: unhealthy sample")  # fast fail, as today
        self.assertIsNone(result["session"])
        self.assertLess(clock(), self.DEPLOY + 600)

    def test_holiday_and_early_close_come_from_the_calendar(self):
        deploy = at("2026-11-25T22:00:00Z")      # Wednesday after the close
        open_at = at("2026-11-27T14:30:00Z")     # Friday 09:30 ET; Thursday is absent
        close_at = at("2026-11-27T18:00:00Z")    # 13:00 ET early close
        result, clock, _ = self.run_mode(self.scenario(deploy=deploy, open_at=open_at,
                                                       close_at=close_at), deploy=deploy)
        self.assertEqual(result["outcome"], "ACCEPTED", result["reasons"])
        self.assertEqual(result["calendar"]["sessions"], ["2026-11-27"])
        coverage = result["session"]["coverage"]
        self.assertEqual([c["session"] for c in coverage], ["2026-11-27"])
        self.assertEqual((coverage[0]["open_local"], coverage[0]["close_local"]), ("09:30", "13:00"))
        self.assertEqual(coverage[0]["samples"], 210)
        self.assertLessEqual(clock(), close_at + 60)  # stopped at the early close

    def test_in_session_deploy_requires_remainder_plus_next_full_session(self):
        sessions = accept_window.load_sessions(self.calendar)
        intervals = accept_window.coverage_intervals(sessions, at("2026-10-05T18:00:00Z"))
        self.assertEqual([(i["session"], i["partial"]) for i in intervals],
                         [("2026-10-05", True), ("2026-10-06", False)])
        self.assertEqual(intervals[0]["from"], at("2026-10-05T18:00:00Z"))
        self.assertEqual(intervals[0]["to"], at("2026-10-05T20:00:00Z"))
        self.assertEqual(intervals[1]["from"], at("2026-10-06T13:30:00Z"))
        before_open = accept_window.coverage_intervals(sessions, at("2026-10-05T12:00:00Z"))
        self.assertEqual([i["session"] for i in before_open], ["2026-10-05"])
        with self.assertRaises(ValueError):
            accept_window.coverage_intervals(sessions[:2], at("2026-10-05T18:00:00Z"))

    def test_page_detected_from_open_incidents_alone(self):
        payload = session_health()
        payload["open_incidents"] = ["worker_cycle_failed"]
        self.assertTrue(accept_window.worker_cycle_failed_page(payload))
        self.assertFalse(accept_window.worker_cycle_failed_page(session_health()))
        self.assertFalse(accept_window.sample_fails(session_health("degraded")))

    def test_main_exit_codes(self):
        orig = accept_window.run_next_session

        def main_with(entries, deploy=None):
            deploy = self.DEPLOY if deploy is None else deploy
            clock, sleep, fetch, _ = self.journal(entries, deploy)
            with mock.patch.object(accept_window, "run_next_session",
                                   lambda *a, **k: orig(*a, clock=clock, sleep=sleep, fetch=fetch,
                                                        log=mock.Mock(), **k)), \
                    mock.patch("sys.stdout", new_callable=io.StringIO) as out:
                code = accept_window.main(["--minutes", "5", "--next-session", "--sessions-json",
                                           str(self.calendar), "--deployed-at",
                                           "2026-10-03T20:00:00Z"])
            return code, json.loads(out.getvalue())
        code, result = main_with(self.scenario())
        self.assertEqual((code, result["outcome"]), (0, "ACCEPTED"))
        code, result = main_with(self.scenario(failure_at=self.OPEN + 40 * 60))
        self.assertEqual((code, result["outcome"]), (1, "FAILED"))
        code, result = main_with(self.scenario(session_until=self.OPEN + 3600))
        self.assertEqual((code, result["outcome"]), (2, "PENDING"))
        with self.assertRaises(SystemExit), mock.patch("sys.stderr", new_callable=io.StringIO):
            accept_window.main(["--next-session"])
        self.assertEqual(accept_window.parse_when("2026-10-03T20:00:00Z"), self.DEPLOY)
        self.assertEqual(accept_window.parse_when(str(int(self.DEPLOY))), self.DEPLOY)

    def test_legacy_window_output_is_unchanged(self):
        entries = [json.dumps({"__REALTIME_TIMESTAMP": str(int((1000.0 + 60 * (i + 1)) * 1e6)),
                               "MESSAGE": json.dumps(health("healthy", protection_status="all_protected"))})
                   for i in range(5)]
        orig_ssh, orig_run = _common.ssh, accept_window.run
        self.addCleanup(setattr, _common, "ssh", orig_ssh)
        self.addCleanup(setattr, accept_window, "run", orig_run)
        _common.ssh = lambda cmd, timeout=60: "\n".join(entries)
        clock = {"t": 1000.0}
        accept_window.run = lambda m, i, g: orig_run(
            m, i, g, clock=lambda: clock["t"], sleep=lambda s: clock.__setitem__("t", clock["t"] + s))
        with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            code = accept_window.main(["--minutes", "5"])
        self.assertEqual(code, 0)
        self.assertEqual(out.getvalue(), LEGACY_WINDOW_OUTPUT)


class GitRepoCase(unittest.TestCase):
    """A throwaway git repo so freeze/gate run real git offline."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name).resolve()
        for module in (_common, freeze_release):
            orig = module.REPO
            self.addCleanup(setattr, module, "REPO", orig)
            module.REPO = self.repo
        self.run_git("init", "-q")
        self.run_git("config", "user.email", "t@example.invalid")
        self.run_git("config", "user.name", "t")
        self.commit({"docs/a.md": "a"})
        self.base = self.head()
        self.baseline = self.repo / "baseline.json"
        self.baseline.write_text("{}")
        self.tests = self.repo / "tests.txt"
        self.tests.write_text("10 passed")

    def run_git(self, *args):
        return subprocess.run(["git", *args], cwd=self.repo, check=True,
                              capture_output=True, text=True).stdout

    def commit(self, files):
        for name, text in files.items():
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        self.run_git("add", *files)
        self.run_git("commit", "-q", "-m", "c")

    def head(self):
        return self.run_git("rev-parse", "HEAD").strip()

    def freeze(self, name="manifest.json", delta_from=None):
        manifest = freeze_release.build(self.base, "HEAD", self.baseline, self.tests, delta_from)
        path = self.repo / ".." / f"{self.repo.name}-{name}"
        _common.write_json(path, manifest)
        self.addCleanup(path.unlink)
        return path, manifest

    def review(self, manifest_path, who, verdict="GO"):
        manifest = json.loads(manifest_path.read_text())
        path = manifest_path.parent / f"{self.repo.name}-review-{who}-{manifest_path.name}"
        path.write_text(json.dumps({
            "verdict": verdict, "revision": manifest["revision"],
            "manifest_sha256": _common.sha256_file(manifest_path),
            "reviewer_agent_id": who, "evidence": ["read diff"], "blocking_findings": []}))
        self.addCleanup(path.unlink)
        return path


class FreezeAndGateTests(GitRepoCase):
    def test_freeze_records_hashes_and_tier(self):
        self.commit({"backend/src/swing_trading_assistant/worker.py": "x = 1\n"})
        _, manifest = self.freeze()
        self.assertEqual(manifest["tier"], "T2")
        self.assertEqual(manifest["revision"], self.head())
        self.assertEqual(manifest["files"]["backend/src/swing_trading_assistant/worker.py"],
                         _common.sha256_bytes(b"x = 1\n"))
        self.assertEqual(manifest["tests"]["sha256"], _common.sha256_bytes(b"10 passed"))

    def test_t0_needs_no_review(self):
        self.commit({"docs/b.md": "b"})
        path, _ = self.freeze()
        self.assertEqual(check_release_gate.check(path, [])["tier"], "T0")

    def test_t1_needs_one(self):
        self.commit({"backend/src/swing_trading_assistant/notifier.py": "n"})
        path, _ = self.freeze()
        with self.assertRaises(ValueError):
            check_release_gate.check(path, [])
        self.assertEqual(check_release_gate.check(path, [self.review(path, "r1")])["verdict"], "GO")

    def test_t2_needs_two_distinct(self):
        self.commit({"deploy/x.py": "d"})
        path, _ = self.freeze()
        r1 = self.review(path, "r1")
        with self.assertRaises(ValueError):
            check_release_gate.check(path, [r1])
        with self.assertRaises(ValueError):
            check_release_gate.check(path, [r1, r1])
        self.assertEqual(len(check_release_gate.check(path, [r1, self.review(path, "r2")])
                             ["reviewers"]), 2)

    def test_no_go_and_stale_review_rejected(self):
        self.commit({"deploy/x.py": "d"})
        path, _ = self.freeze()
        with self.assertRaises(ValueError):
            check_release_gate.check(path, [self.review(path, "r1"),
                                            self.review(path, "r2", verdict="NO-GO")])
        old = self.review(path, "r3")
        self.commit({"deploy/x.py": "d2"})
        new, _ = self.freeze("m2.json")
        with self.assertRaises(ValueError):
            check_release_gate.check(new, [old, self.review(new, "r4")])

    def test_unrelated_later_commit_keeps_go(self):
        self.commit({"backend/a.py": "a"})
        path, _ = self.freeze()
        r1 = self.review(path, "r1")
        self.commit({"docs/later.md": "later"})
        self.assertEqual(check_release_gate.check(path, [r1])["verdict"], "GO")

    def test_released_file_changed_after_freeze_rejected(self):
        self.commit({"backend/a.py": "a"})
        path, _ = self.freeze()
        r1 = self.review(path, "r1")
        self.commit({"backend/a.py": "a2"})
        with self.assertRaises(ValueError):
            check_release_gate.check(path, [r1])

    def test_delta_rereview_for_t1_fix(self):
        self.commit({"deploy/x.py": "d"})
        first, _ = self.freeze()
        go = self.review(first, "r1")
        self.commit({"backend/scripts/helper.py": "fix"})
        second, manifest = self.freeze("m2.json", delta_from=first)
        self.assertEqual(manifest["delta_from"]["tier"], "T1")
        with self.assertRaises(ValueError):  # carried review alone is not enough
            check_release_gate.check(second, [go])
        result = check_release_gate.check(second, [go, self.review(second, "r2")])
        self.assertTrue(result["delta"])

    def test_delta_refused_when_fix_touches_t2(self):
        self.commit({"deploy/x.py": "d"})
        first, _ = self.freeze()
        self.commit({"deploy/x.py": "d2"})
        with self.assertRaises(ValueError):
            self.freeze("m2.json", delta_from=first)


class T12ToolingTests(GitRepoCase):
    def test_freeze_excludes_t0_docs_from_released_files(self):
        self.commit({"backend/a.py": "a", "docs/runbook.md": "r"})
        path, manifest = self.freeze()
        self.assertEqual(list(manifest["files"]), ["backend/a.py"])
        self.assertEqual(manifest["unreleased_t0_files"], ["docs/runbook.md"])
        r1 = self.review(path, "r1")
        self.commit({"docs/runbook.md": "runbook fix"})  # no longer invalidates the freeze
        self.assertEqual(check_release_gate.check(path, [r1])["verdict"], "GO")

    def test_t0_only_freeze_still_hashes_files(self):
        self.commit({"docs/b.md": "b"})
        _, manifest = self.freeze()
        self.assertEqual(list(manifest["files"]), ["docs/b.md"])

    def _review_with(self, manifest_path, who, revision):
        path = self.review(manifest_path, who)
        data = json.loads(path.read_text())
        data["revision"] = revision
        path.write_text(json.dumps(data))
        return path

    def test_gate_accepts_unique_short_sha(self):
        self.commit({"backend/a.py": "a"})
        path, manifest = self.freeze()
        short = self._review_with(path, "r1", manifest["revision"][:10])
        self.assertEqual(check_release_gate.check(path, [short])["verdict"], "GO")

    def test_gate_rejects_too_short_or_wrong_sha(self):
        self.commit({"backend/a.py": "a"})
        path, manifest = self.freeze()
        for bad in (manifest["revision"][:6], "0" * 12, manifest["revision"][:10] + "zz"):
            with self.assertRaises(ValueError):
                check_release_gate.check(path, [self._review_with(path, "r-" + bad[:8], bad)])

    def test_brief_embeds_exact_gate_template(self):
        self.commit({"backend/a.py": "a"})
        path, manifest = self.freeze()
        with mock.patch.object(review_brief, "git", _common.git):
            text = review_brief.build(self.base, "HEAD", None, None, path)
        start = text.index("```json") + len("```json")
        template = json.loads(text[start:text.index("```", start)])
        self.assertEqual(template["revision"], manifest["revision"])
        self.assertEqual(template["manifest_sha256"], _common.sha256_file(path))
        self.assertEqual(template["blocking_findings"], [])
        self.assertIn("reviewer_agent_id", template)


class StageReleaseTests(unittest.TestCase):
    def test_refuses_dependency_changes(self):
        with self.assertRaises(ValueError):
            stage_release.plan({"revision": "a" * 40, "files": {"backend/pyproject.toml": "x"}})

    def test_commands_are_offline_and_never_touch_latest_or_compose(self):
        commands = stage_release.build_commands(stage_release.plan({"revision": "b" * 40}))
        self.assertIn("docker build -q --network none", commands)
        self.assertNotIn(":latest", commands)
        self.assertNotIn("compose", commands.replace("compose.yaml", ""))
        self.assertIn("swing-trading-assistant-worker:stage-" + "b" * 12, commands)

    def test_verify_flags_every_mismatch(self):
        p = stage_release.plan({"revision": "c" * 40})
        result = stage_release.parse_output(
            "IMAGE=sha256:1\nLABEL=other\nALEMBIC=x y\nHASH backend/scripts/a.py 00\n")
        problems = stage_release.verify(p, result, "0039_x")
        self.assertTrue(any("label" in item for item in problems))
        self.assertTrue(any("import" in item for item in problems))
        self.assertTrue(any("alembic" in item for item in problems))
        self.assertTrue(any("tags" in item for item in problems))

    def test_host_scripts_are_the_systemd_entrypoints(self):
        repo = HERE.parents[1]
        units = "".join(path.read_text() for path in (repo / "deploy/systemd").glob("*.service"))
        for script in stage_release.HOST_SCRIPTS:
            self.assertTrue((repo / script).is_file(), script)
        for script in ("cloud_health_alert", "cloud_backup.py", "cloud_dividends.py"):
            self.assertIn(script, units)
        self.assertIn("backend/scripts/cloud_dividends.py", stage_release.HOST_SCRIPTS)


LOCK_A = ("alembic==1.20.0 \\\n    --hash=sha256:" + "a" * 64 + "\n"
          "tzdata==2026.5 ; sys_platform == 'win32' \\\n    --hash=sha256:" + "b" * 64 + "\n")
PINNED = "python:3.12.14-slim-bookworm@sha256:" + "7" * 64
FLOATING = "FROM python:3.12-slim-bookworm AS base\n"
LOCKED_RUN = "RUN pip install --require-hashes --no-deps -r requirements.lock\n"
FREEZE_A = ["alembic==1.20.0", "pip==25.0.1", "swing-trading-assistant @ file:///app/backend"]


class StageFullBuildTests(unittest.TestCase):
    rev = "d" * 40

    def manifest(self, *files):
        return {"revision": self.rev, "base": "e" * 40, "files": {f: "x" for f in files}}

    def test_default_mode_refuses_every_dependency_file(self):
        for path in stage_release.DEPENDENCY_FILES:
            with self.assertRaisesRegex(ValueError, "--full-build"):
                stage_release.plan(self.manifest(path))

    def test_full_build_refuses_without_dependency_change(self):
        with self.assertRaisesRegex(ValueError, "without a dependency change"):
            stage_release.plan(self.manifest("backend/src/x.py"), full_build=True)

    def test_full_build_refuses_dependency_change_without_lock(self):
        for files in (["backend/pyproject.toml"], ["backend/Dockerfile"],
                      ["backend/pyproject.toml", "backend/Dockerfile"]):
            with self.assertRaisesRegex(ValueError, "without a reviewed lock change"):
                stage_release.plan(self.manifest(*files), full_build=True)

    def test_full_build_allowed_with_lock_change(self):
        p = stage_release.plan(self.manifest("backend/pyproject.toml",
                                             "backend/requirements.lock"), full_build=True)
        self.assertTrue(p["full_build"])
        self.assertEqual(p["dependency_files"],
                         ["backend/pyproject.toml", "backend/requirements.lock"])
        self.assertTrue(p["base_tag"].startswith("swing-stage-full-base:"))

    def test_full_build_commands_touch_nothing_running(self):
        p = stage_release.plan(self.manifest("backend/requirements.lock"), full_build=True)
        p["base_ref"] = PINNED
        commands = stage_release.build_commands(p)
        self.assertIn("docker build -q --pull=false --target runtime -f tree/backend/Dockerfile",
                      commands)
        self.assertIn("docker build -q --network none -f Dockerfile", commands)
        self.assertNotIn(":latest", commands)
        self.assertNotIn("compose", commands.replace("compose.yaml", ""))
        self.assertNotIn("docker tag \"$base\"", commands)  # running image is only read
        for step in commands.split(" && "):
            if "docker run" in step:
                self.assertIn("--rm --network none", step)
        self.assertIn("FREEZE", commands)
        self.assertIn("RUNNING", commands)
        self.assertIn("swing-trading-assistant-api:stage-" + "d" * 12, commands)
        for key in ("BASE_LAYERS", "CANDIDATE_LAYERS", "RUNNING_LAYERS", "BASE_PYTHON",
                    "CANDIDATE_PYTHON", "RUNNING_PYTHON"):
            self.assertIn(f"echo {key}=", commands)
        self.assertIn(f"docker pull -q {PINNED}", commands)  # by digest, only if missing
        self.assertNotIn("3.12-slim-bookworm)", commands)

    def test_dockerfile_base_must_be_digest_pinned(self):
        repo_dockerfile = (Path(stage_release.REPO) / "backend/Dockerfile").read_text()
        self.assertRegex(stage_release.from_refs(repo_dockerfile)[0],
                         r"^python:3\.12\.14-slim-bookworm@sha256:[0-9a-f]{64}$")
        self.assertEqual(stage_release.from_refs(
            "FROM a@sha256:1 AS base\nFROM base AS dev\nFROM --platform=x base AS rt\n"),
            ["a@sha256:1"])
        floating = FLOATING + LOCKED_RUN
        self.assertTrue(any("not pinned by digest" in item
                            for item in stage_release.dockerfile_problems(floating)))
        self.assertEqual(stage_release.dockerfile_problems(f"FROM {PINNED} AS base\n"
                                                           + LOCKED_RUN), [])
        two = f"FROM {PINNED} AS a\nFROM {PINNED[:-1]}0 AS b\n" + LOCKED_RUN
        self.assertTrue(any("more than one" in item
                            for item in stage_release.dockerfile_problems(two)))

    def test_reviewed_base_change_only_moves_a_pinned_from(self):
        pinned = f"FROM {PINNED} AS base\n"
        other = f"FROM {PINNED[:-1]}0 AS base\n"
        self.assertTrue(stage_release.reviewed_base_change(pinned, other))
        self.assertFalse(stage_release.reviewed_base_change(pinned, pinned + "RUN x\n"))
        # Floating -> pinned (this release) is not a reviewed base: still enforced.
        self.assertFalse(stage_release.reviewed_base_change(FLOATING, pinned))
        self.assertFalse(stage_release.reviewed_base_change(None, pinned))

    def base_result(self, **over):
        result = {"base_image_digest": "python@sha256:" + "7" * 64,
                  "base_layers": "l1 l2", "base_python": "3.12.14",
                  "candidate_layers": "l1 l2 c3", "candidate_python": "3.12.14",
                  "running_layers": "l1 l2 r3 r4", "running_python": "3.12.14"}
        result.update(over)
        return result

    def test_base_matching_running_image_passes_and_is_recorded(self):
        problems, record = stage_release.verify_base(self.base_result())
        self.assertEqual(problems, [])
        self.assertEqual(record["python_version"], "3.12.14")
        self.assertEqual(record["base_layers"], ["l1", "l2"])
        self.assertEqual(record["base_image_digest"], "python@sha256:" + "7" * 64)
        self.assertFalse(record["base_change_reviewed"])

    def test_base_drift_from_running_image_is_no_stage(self):
        newer = self.base_result(base_layers="n1 n2", candidate_layers="n1 n2 c3",
                                 base_python="3.12.15", candidate_python="3.12.15")
        problems, _ = stage_release.verify_base(newer)
        self.assertTrue(any("lower layers" in item for item in problems))
        self.assertTrue(any("!= running '3.12.14'" in item for item in problems))
        # Same Python, different Debian layers: still refused.
        problems, _ = stage_release.verify_base(self.base_result(
            base_layers="n1 n2", candidate_layers="n1 n2 c3"))
        self.assertTrue(any("lower layers" in item for item in problems))
        # A reviewed base change (pinned FROM moved) records but does not refuse.
        problems, record = stage_release.verify_base(newer, base_change=True)
        self.assertEqual(problems, [])
        self.assertTrue(record["base_change_reviewed"])

    def test_candidate_must_sit_on_the_pinned_base(self):
        problems, _ = stage_release.verify_base(self.base_result(candidate_layers="x l2 c3"),
                                                base_change=True)
        self.assertTrue(any("not built on the pinned base" in item for item in problems))
        problems, _ = stage_release.verify_base({})
        self.assertTrue(any("not recorded" in item for item in problems))

    def test_parse_output_collects_base_identity(self):
        out = stage_release.parse_output("BASE_LAYERS=sha256:a sha256:b \n"
                                         "RUNNING_PYTHON=3.12.14\n")
        self.assertEqual(out["base_layers"].split(), ["sha256:a", "sha256:b"])
        self.assertEqual(out["running_python"], "3.12.14")

    def test_dockerfile_must_install_only_from_hash_lock(self):
        repo_dockerfile = (Path(stage_release.REPO) / "backend/Dockerfile").read_text()
        self.assertEqual(stage_release.dockerfile_problems(repo_dockerfile), [])
        for bad in ("RUN pip install .\n",
                    "RUN pip install --no-deps -r requirements.lock\n",
                    "RUN pip install --require-hashes --no-deps -r requirements.lock"
                    " && pip install anthropic\n",
                    "RUN pip install --require-hashes --no-deps -r other.txt\n"):
            self.assertTrue(stage_release.dockerfile_problems(bad), bad)

    def test_repo_locks_are_exact_and_hashed(self):
        for lock in stage_release.LOCK_FILES:
            pins = stage_release.lock_pins((Path(stage_release.REPO) / lock).read_text())
            self.assertTrue(pins, lock)
        with self.assertRaisesRegex(ValueError, "without sha256"):
            stage_release.lock_pins("alembic==1.20.0\n")
        with self.assertRaisesRegex(ValueError, "exact pin"):
            stage_release.lock_pins("alembic>=1.20 \\\n    --hash=sha256:" + "a" * 64 + "\n")

    def verify(self, freeze, running, base_lock=None):
        result = {"freeze": freeze, "running_freeze": running, "base_image_digest": "py@sha"}
        base = stage_release.lock_pins(base_lock) if base_lock else {}
        return stage_release.verify_full_build(result, stage_release.lock_pins(LOCK_A), base)

    def test_full_build_accepts_freeze_equal_to_lock(self):
        problems, diff = self.verify(FREEZE_A, ["alembic==1.19.1"])
        self.assertEqual(problems, [])
        self.assertEqual(diff["changed"], {"alembic": ["1.19.1", "1.20.0"]})

    def test_full_build_flags_freeze_drift(self):
        problems, _ = self.verify(["alembic==1.21.0", "evil==1.0"], ["alembic==1.21.0"])
        self.assertTrue(any("!= lock" in item for item in problems))
        self.assertTrue(any("not in the lock: evil" in item for item in problems))
        problems, _ = self.verify(["pip==25.0.1"], ["alembic==1.20.0"])
        self.assertTrue(any("locked but not installed: alembic" in item for item in problems))
        self.assertFalse(any("tzdata" in item for item in problems))  # marker-gated

    def test_full_build_flags_moves_outside_the_reviewed_lock_diff(self):
        # Base lock already pins alembic 1.20.0, so the lock diff is empty, yet the
        # running image has 1.19.1 and an extra package: both are unreviewed moves.
        problems, _ = self.verify(FREEZE_A, ["alembic==1.19.1", "structlog==25.5.0"],
                                  base_lock=LOCK_A)
        self.assertTrue(any(item.startswith("alembic differs") for item in problems))
        self.assertTrue(any(item.startswith("structlog differs") for item in problems))
        problems, _ = self.verify(FREEZE_A, ["alembic==1.20.0"], base_lock=LOCK_A)
        self.assertEqual(problems, [])

    def test_full_build_requires_recorded_evidence(self):
        result = {"freeze": [], "running_freeze": []}
        problems, _ = stage_release.verify_full_build(result, stage_release.lock_pins(LOCK_A), {})
        self.assertTrue(any("no pip freeze" in item for item in problems))
        self.assertTrue(any("digest" in item for item in problems))
        self.assertTrue(any("running worker image" in item for item in problems))

    def test_parse_output_collects_freezes(self):
        out = stage_release.parse_output("FREEZE alembic==1.20.0\nRUNNING alembic==1.19.1\n"
                                         "BASE_IMAGE_DIGEST=python@sha256:1\n")
        self.assertEqual(out["freeze"], ["alembic==1.20.0"])
        self.assertEqual(out["running_freeze"], ["alembic==1.19.1"])
        self.assertEqual(out["base_image_digest"], "python@sha256:1")


if __name__ == "__main__":
    unittest.main()


class DumpSessionsTests(unittest.TestCase):
    def test_rows_from_psql_reads_the_json_line(self):
        import dump_sessions
        out = "BEGIN\n[{\"date\": \"2026-10-05\", \"open\": \"09:30\", \"close\": \"16:00\"}]\nCOMMIT\n"
        self.assertEqual(dump_sessions.rows_from_psql(out),
                         [{"date": "2026-10-05", "open": "09:30", "close": "16:00"}])

    def test_rows_from_psql_rejects_empty(self):
        import dump_sessions
        with self.assertRaises(ValueError):
            dump_sessions.rows_from_psql("BEGIN\n\nCOMMIT\n")
