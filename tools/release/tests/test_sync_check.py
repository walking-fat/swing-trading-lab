"""Offline tests for sync_check. No network: SSH is replaced, `origin` is a local bare repo."""
from __future__ import annotations

import contextlib
import io
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))

import sync_check  # noqa: E402

NOW = datetime(2026, 10, 1, 18, 0, tzinfo=timezone.utc)
BOARD = """# To-do board

## In progress

| Task | Owner | Worktree/branch | State |
|---|---|---|---|
{rows}
## Open

| ID | Task |
|---|---|
| T10 | not in progress |
"""
MIGRATION = 'revision = "{rev}"\ndown_revision = {down}\n'


class PureTests(unittest.TestCase):
    def test_in_progress_rows(self):
        board = BOARD.format(rows="| Fix X | coordinator | claude/x | developing |\n"
                                  "| — | — | — | — |\n")
        self.assertEqual(sync_check.in_progress_rows(board),
                         ["Fix X | coordinator | claude/x | developing"])
        self.assertEqual(sync_check.in_progress_rows(BOARD.format(rows="")), [])

    def test_schema_head(self):
        sources = {"1.py": MIGRATION.format(rev="0001_a", down="None"),
                   "2.py": MIGRATION.format(rev="0002_b", down='"0001_a"')}
        self.assertEqual(sync_check.schema_head(sources), "0002_b")

    def test_parse_worktrees(self):
        trees = sync_check.parse_worktrees(
            "worktree /r\nHEAD aa\nbranch refs/heads/main\n\n"
            "worktree /r/w\nHEAD bb\nbranch refs/heads/claude/x\nlocked\n\n"
            "worktree /gone\nHEAD cc\ndetached\nprunable gitdir file points to non-existent\n")
        self.assertEqual(trees[0], {"path": "/r", "branch": "main"})
        self.assertEqual(trees[1]["branch"], "claude/x")
        self.assertTrue(trees[2]["detached"] and trees[2]["prunable"])

    def test_health_stale_and_unhealthy(self):
        fresh = (NOW - timedelta(minutes=1)).isoformat()
        self.assertTrue(sync_check.check_health(
            {"health": {"status": "healthy", "line_time": fresh}}, NOW).ok)
        self.assertFalse(sync_check.check_health(
            {"health": {"status": "critical", "line_time": fresh}}, NOW).ok)
        old = (NOW - timedelta(minutes=30)).isoformat()
        self.assertFalse(sync_check.check_health(
            {"health": {"status": "healthy", "line_time": old}}, NOW).ok)
        self.assertFalse(sync_check.check_health(None, NOW).ok)


class RepoTests(unittest.TestCase):
    """Real git in a temp repo with a local bare `origin`; SSH is a fake snapshot."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.repo, self.origin = root / "repo", root / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", str(self.origin)], check=True)
        self.repo.mkdir()
        orig_repo = sync_check.REPO
        self.addCleanup(setattr, sync_check, "REPO", orig_repo)
        sync_check.REPO = self.repo
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "t@example.invalid")
        self.git("config", "user.name", "t")
        self.git("config", "core.hooksPath", "/dev/null")
        self.git("remote", "add", "origin", str(self.origin))
        self.commit({"docs/handoff/README.md": BOARD.format(rows=""),
                     "backend/migrations/versions/0001_a.py":
                         MIGRATION.format(rev="0001_a", down="None"),
                     "backend/src/app.py": "v1\n"})
        self.git("tag", "deployed/2026-10-01-a")
        self.git("push", "-q", "origin", "main", "deployed/2026-10-01-a")
        self.deployed = self.head()
        self.markers = {role: self.deployed for role in sync_check.ROLES}
        self.snap = {"markers": self.markers, "schema_revision": "0001_a",
                     "health": {"status": "healthy",
                                "line_time": datetime.now(timezone.utc).isoformat()}}
        orig_host = sync_check.host_snapshot
        self.addCleanup(setattr, sync_check, "host_snapshot", orig_host)
        sync_check.host_snapshot = lambda: self.snap

    def git(self, *args, cwd=None):
        return subprocess.run(["git", *args], cwd=cwd or self.repo, check=True,
                              capture_output=True, text=True).stdout

    def commit(self, files, cwd=None):
        cwd = cwd or self.repo
        for name, text in files.items():
            path = cwd / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        self.git("add", *files, cwd=cwd)
        self.git("commit", "-q", "-m", "c", cwd=cwd)

    def head(self):
        return self.git("rev-parse", "HEAD").strip()

    def report(self):
        sections = sync_check.collect()
        return {s.name: s for s in sections}, sync_check.render(sections, NOW)

    def quiet_main(self):
        with contextlib.redirect_stdout(io.StringIO()):
            return sync_check.main([])

    def bad(self):
        return sorted(name for name, s in self.report()[0].items() if not s.ok)

    def test_in_sync(self):
        _, text = self.report()
        self.assertEqual(self.bad(), [], text)
        self.assertIn("RESULT: IN SYNC", text)
        self.assertEqual(self.quiet_main(), 0)

    def test_docs_only_change_after_push_is_in_sync(self):
        self.commit({"docs/x.md": "x"})
        self.git("push", "-q", "origin", "main")
        self.assertEqual(self.bad(), [])

    def test_unpushed_and_undeployed_runtime(self):
        self.commit({"backend/src/app.py": "v2\n"})
        self.assertEqual(self.bad(), ["remote", "runtime"])
        self.assertEqual(self.quiet_main(), 1)

    def test_marker_behind_tag(self):
        self.commit({"backend/src/app.py": "v2\n"})
        self.git("tag", "deployed/2026-10-02-b")
        self.git("push", "-q", "origin", "main", "deployed/2026-10-02-b")
        sections, _ = self.report()
        self.assertFalse(sections["deploy"].ok)
        self.assertTrue(any("behind tag" in line for line in sections["deploy"].lines))
        self.assertTrue(sections["runtime"].ok)

    def test_marker_on_docs_only_ancestor_is_ok(self):
        self.commit({"docs/x.md": "x"})
        self.git("tag", "deployed/2026-10-02-b")
        self.git("push", "-q", "origin", "main", "deployed/2026-10-02-b")
        self.assertEqual(self.bad(), [])  # markers still at the older, runtime-identical commit

    def test_host_script_release_ages_only_host_monitor(self):
        self.commit({"backend/scripts/cloud_healthcheck.py": "v2\n"})
        self.git("tag", "deployed/2026-10-02-b")
        self.git("push", "-q", "origin", "main", "deployed/2026-10-02-b")
        new = self.head()
        self.markers.update({"host-monitor": new, "release": new})
        self.assertEqual(self.bad(), [])  # container roles never run host scripts
        self.markers["host-monitor"] = self.deployed
        sections, _ = self.report()
        behind = [line for line in sections["deploy"].lines if "behind tag" in line]
        self.assertEqual(len(behind), 1)
        self.assertIn("host-monitor", behind[0])

    def test_tag_not_pushed_and_schema_mismatch(self):
        self.git("tag", "deployed/2026-10-02-local")
        self.snap["schema_revision"] = "0000_old"
        self.assertEqual(self.bad(), ["deploy", "schema"])

    def test_host_failure_is_reported_not_raised(self):
        def boom():
            raise RuntimeError("ssh failed (255)")
        sync_check.host_snapshot = boom
        _, text = self.report()
        self.assertIn("ssh failed", text)
        self.assertEqual(self.bad(), ["deploy", "health", "schema"])

    def test_worktree_statuses(self):
        trees = self.repo.parent
        self.git("worktree", "add", "-q", "-b", "claude/merged", str(trees / "wt-merged"))
        self.git("worktree", "add", "-q", "-b", "claude/work", str(trees / "wt-work"))
        self.commit({"docs/w.md": "w"}, cwd=trees / "wt-work")
        self.git("worktree", "add", "-q", "-b", "claude/dirty", str(trees / "wt-dirty"))
        (trees / "wt-dirty" / "scratch.txt").write_text("x")
        lines = "\n".join(self.report()[0]["worktrees"].lines)
        self.assertIn("claude/merged: merged-and-removable", lines)
        self.assertIn("claude/work: unmerged (1 commit(s) ahead)", lines)
        self.assertIn("claude/dirty: dirty", lines)

    def test_public_extra_remote_and_visibility(self):
        sections, text = self.report()
        self.assertIn("origin is not on GitHub", text)
        self.git("remote", "add", "public", str(self.origin))
        self.assertEqual(self.bad(), ["public"])
        self.git("remote", "remove", "public")
        orig = sync_check.repo_visibility
        self.addCleanup(setattr, sync_check, "repo_visibility", orig)
        sync_check.repo_visibility = lambda url: "PUBLIC"
        self.assertEqual(self.bad(), ["public"])
        self.assertIn("must be private", self.report()[1])
        sync_check.repo_visibility = lambda url: "PRIVATE"
        self.assertEqual(self.bad(), [])

        def fail(url):
            raise RuntimeError("gh: not logged in")
        sync_check.repo_visibility = fail
        self.assertEqual(self.bad(), ["public"])

    def test_public_origin_is_the_public_remote(self):
        self.commit({"tools/public/checks/public-remote.txt": f"# public\n{self.origin}\n"})
        self.git("push", "-q", "origin", "main")
        self.assertEqual(self.bad(), ["public"])
        self.assertIn("is the public repository", self.report()[1])

    def test_public_copy_pending_is_reported_not_failed(self):
        self.commit({"tools/public/rules/private-paths.txt": "docs\n"})
        self.git("push", "-q", "origin", "main")
        copy = self.repo.parent / sync_check.PUBLIC_COPY_NAME
        subprocess.run(["git", "init", "-q", "-b", "main", str(copy)], check=True)
        self.assertIn("no usable build stamp", self.report()[1])
        (copy / ".git" / "public-export-stamp").write_text(f"source={self.head()}\ncopy=x\n")
        self.assertIn("nothing new for the public copy", self.report()[1])
        self.commit({"docs/handoff/README.md": BOARD.format(rows="") + "\nnote\n"})
        self.assertIn("nothing new for the public copy", self.report()[1])
        self.commit({"tools/x.py": "x\n"})
        self.commit({"tools/y.py": "y\n", "docs/z.md": "z\n"})
        self.git("push", "-q", "origin", "main")
        _, text = self.report()
        self.assertIn("2 commit(s) on main since the last build", text)
        self.assertIn("has not been pushed yet", text)
        self.assertEqual(self.bad(), [], text)

    def test_board_in_progress_rows(self):
        self.commit({"docs/handoff/README.md":
                     BOARD.format(rows="| Fix X | worker | claude/x | developing |\n")})
        self.git("push", "-q", "origin", "main")
        sections, _ = self.report()
        self.assertFalse(sections["board"].ok)
        self.assertIn("Fix X", sections["board"].lines[0])


if __name__ == "__main__":
    unittest.main()
