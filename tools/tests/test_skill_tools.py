"""Offline safety invariants; test records are fixtures, never real approvals."""
import hashlib
import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "skills/swing-bugfix-release/scripts"


def load(name):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


gate = load("check_release_gate")
maintenance = load("maintenance_preview")


class ReleaseGateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        bundle = self.root / "bundle"
        bundle.mkdir()
        self.payload = bundle / "candidate.txt"
        self.payload.write_text("reviewed candidate")
        self.manifest = bundle / "manifest.json"
        self.manifest.write_text(json.dumps({"revision": "a" * 40,
            "files": {"candidate.txt": hashlib.sha256(self.payload.read_bytes()).hexdigest()}}))
        self.reviews = []
        for identity in ("fixture-one", "fixture-two"):
            path = self.root / (identity + ".json")
            path.write_text(json.dumps({"verdict": "GO", "revision": "a" * 40,
                "manifest_sha256": hashlib.sha256(self.manifest.read_bytes()).hexdigest(),
                "reviewer_agent_id": identity, "evidence": ["offline fixture"],
                "blocking_findings": []}))
            self.reviews.append(path)

    def mutate_review(self, **values):
        review = json.loads(self.reviews[1].read_text())
        review.update(values)
        self.reviews[1].write_text(json.dumps(review))

    def assert_blocked(self):
        with self.assertRaises(ValueError):
            gate.check(self.manifest, self.reviews)

    def test_intact_fixture(self):
        self.assertEqual(gate.check(self.manifest, self.reviews)["verdict"], "GO")

    def test_changed_payload(self):
        self.payload.write_text("unreviewed")
        self.assert_blocked()

    def test_extra_file(self):
        (self.payload.parent / "unstaged.py").write_text("x")
        self.assert_blocked()

    def test_old_manifest_review(self):
        self.mutate_review(manifest_sha256="0" * 64)
        self.assert_blocked()

    def test_wrong_revision(self):
        self.mutate_review(revision="b" * 40)
        self.assert_blocked()

    def test_same_reviewer(self):
        self.mutate_review(reviewer_agent_id="fixture-one")
        self.assert_blocked()

    def test_no_go(self):
        self.mutate_review(verdict="NO-GO")
        self.assert_blocked()

    def test_self_review(self):
        self.mutate_review(reviewer_agent_id="/root")
        self.assert_blocked()

    def test_evidence_must_be_list(self):
        self.mutate_review(evidence="trust me")
        self.assert_blocked()

    def test_unresolved_blocker(self):
        self.mutate_review(blocking_findings=["unsafe"])
        self.assert_blocked()

    def test_duplicate_json_key(self):
        self.reviews[1].write_text('{"verdict":"NO-GO","verdict":"GO"}')
        self.assert_blocked()

    def test_symlink_directory(self):
        (self.payload.parent / "hidden").symlink_to(self.root, target_is_directory=True)
        self.assert_blocked()

    def test_path_escape(self):
        m = json.loads(self.manifest.read_text())
        m["files"] = {"../outside": "a" * 64}
        self.manifest.write_text(json.dumps(m))
        self.assert_blocked()


class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        (self.root / ".git").mkdir()
        self.cache = self.root / ".pytest_cache"
        self.cache.mkdir()
        (self.cache / "x").write_text("regenerable")
        for p in (self.cache / "x", self.cache):
            os.utime(p, (100, 100))

    def preview(self, complete=True):
        return maintenance.preview(self.root, "fixture-task", task_complete=complete,
                                   now=maintenance.MIN_AGE_SECONDS + 200)

    def test_dry_run_does_not_mutate(self):
        result = self.preview()
        self.assertTrue(result["candidates"][0]["eligible"])
        self.assertEqual(result["mutations"], 0)
        self.assertTrue((self.cache / "x").exists())

    def test_active_task(self):
        self.assertEqual(self.preview(False)["candidates"][0]["reason"], "active_task")

    def test_recent(self):
        os.utime(self.cache / "x", None)
        self.assertFalse(self.preview()["candidates"][0]["eligible"])

    def test_symlink(self):
        (self.cache / "external").symlink_to(self.root / ".git", target_is_directory=True)
        self.assertEqual(self.preview()["candidates"][0]["reason"], "unsafe_entry")

    def test_hardlink(self):
        os.link(self.cache / "x", self.cache / "linked")
        self.assertEqual(self.preview()["candidates"][0]["reason"], "unsafe_entry")

    def test_protected_paths_not_scanned(self):
        for name in ("backups", "data", "postgres-data", "migrations", "secrets"):
            (self.root / name).mkdir()
            (self.root / name / "precious").write_text("keep")
        self.assertEqual([c["path"] for c in self.preview()["candidates"]], [".pytest_cache"])

    def test_noncheckout_rejected(self):
        with self.assertRaises(ValueError):
            maintenance.preview(self.cache, "fixture-task")


if __name__ == "__main__":
    unittest.main()
