"""Tests for the public-copy tools. No network: every remote is a local bare repository.

The end-to-end tests build a throwaway private repository with a copy of tools/public in
it, so export_public.sh and push_public.sh run exactly as they do for real. They are
skipped when git-filter-repo or gitleaks is not installed.

Sample identifiers are put together from pieces, so this file does not trip the checks
it tests.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLS))

import check_public  # noqa: E402

REAL_IP = ".".join(["8", "8", "4", "4"])
PRIVATE_IP = ".".join(["172", "26", "7", "9"])
REAL_EMAIL = "someone" + "@" + "gmail.com"
KEY_ID = "PK" + "A1B2C3D4E5F6G7H8I9"
ACCOUNT_ID = "PA" + "3" + "ABCDEFGH1"
ARN = "arn:aws:iam::" + "4" * 12 + ":role/x"
PHONE = "415" + "-" + "555" + "-" + "0134"
HOME = "/Users/" + "alice" + "/x"


class PureTests(unittest.TestCase):
    def test_is_code(self):
        for path in ("a/b.py", "Makefile", "backend/Dockerfile", "compose.yaml", ".gitignore",
                     "deploy/systemd/x.timer", "frontend/src/a.tsx"):
            self.assertTrue(check_public.is_code(path), path)
        for path in ("README.md", "notes.txt", "data/x.csv", "a.json", "shot.png", "LICENSE",
                     ".env.example", "tools/git-hooks/pre-push", "x.ipynb", "odd.xyz"):
            self.assertFalse(check_public.is_code(path), path)

    def test_unlisted_documents(self):
        paths = {"a.py", "README.md", "docs/new.md", "x.json"}
        self.assertEqual(check_public.unlisted_documents(paths, {"README.md"}),
                         ["docs/new.md", "x.json"])

    def test_identifiers_found(self):
        cases = {
            "ip address": [f"host = '{REAL_IP}'", f"ssh ubuntu@{PRIVATE_IP}", f"allow {PRIVATE_IP}/32"],
            "host name with an address": ["on ip-" + PRIVATE_IP.replace(".", "-")],
            "email address": [f"mail {REAL_EMAIL} now"],
            "broker account or key id": [f"key={KEY_ID}", f"account {ACCOUNT_ID}"],
            "cloud account id": [ARN],
            "phone number": [f"call {PHONE}"],
            "home folder": [f"cd {HOME}"],
            "access host name": ["https://my-team.cloudflareaccess" + ".com/x"],
        }
        for kind, lines in cases.items():
            for line in lines:
                kinds = [k for k, _ in check_public.scan_text(line, set())]
                self.assertIn(kind, kinds, line)

    def test_identifiers_not_found(self):
        clean = [
            "curl http://127.0.0.1:8000/health", "bind 0.0.0.0", "ssh 203.0.113.10",
            "version 1.2.3", "pkg==10.20.300.4000", "a@example.com", "+@pytest.fixture",
            "    @pytest.mark.parametrize('x', [1])",
            "x <16745867+someone@users.noreply.github.com>", "cd /Users/owner/x",
            "/home/ubuntu/app", "arn:aws:iam::123456789012:role/x", "2026-12-23T08:00:00",
            "on ip-10-0-0-10", "example-team.cloudflareaccess.com", "sha 0123456789abcdef",
            "1,234,567.89", "id 4155550134",
        ]
        for line in clean:
            self.assertEqual(check_public.scan_text(line, set()), [], line)

    def test_allow_list(self):
        self.assertEqual(check_public.scan_text(f"mail {REAL_EMAIL}", {REAL_EMAIL}), [])

    def test_private_matcher(self):
        with tempfile.TemporaryDirectory() as tmp:
            rules = Path(tmp) / "private-paths.txt"
            rules.write_text("tools/public/rules\nregex:^docs/(?!keep\\.md$).*\n")
            is_private = check_public.private_matcher(rules)
        self.assertTrue(is_private("docs/board.md"))
        self.assertTrue(is_private("tools/public/rules/mailmap"))
        self.assertFalse(is_private("docs/keep.md"))
        self.assertFalse(is_private("tools/public/rules.py"))


ENV = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
       "GIT_AUTHOR_NAME": "Tester", "GIT_AUTHOR_EMAIL": "tester@example.com",
       "GIT_COMMITTER_NAME": "Tester", "GIT_COMMITTER_EMAIL": "tester@example.com"}
ENV.pop("FORCE", None)
ENV.pop("PUBLIC_PUSH_GUARD", None)


def sh(*args: str, cwd: Path, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(list(args), cwd=cwd, env=env or ENV, capture_output=True, text=True,
                          check=False)


@unittest.skipUnless(shutil.which("git-filter-repo") and shutil.which("gitleaks"),
                     "needs git-filter-repo and gitleaks")
class EndToEndTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name).resolve()
        self.private = root / "private"
        self.copy = root / "swing-trading-lab"
        self.private_origin = root / "private-origin.git"
        self.public_remote = root / "public.git"
        for bare in (self.private_origin, self.public_remote):
            self.git(root, "init", "--quiet", "--bare", "-b", "main", str(bare))
        self.git(root, "init", "--quiet", "-b", "main", str(self.private))
        tools = self.private / "tools/public"
        tools.mkdir(parents=True)
        for name in ("export_public.sh", "push_public.sh", "check_public.py", "gitleaks.toml"):
            shutil.copy2(TOOLS / name, tools / name)
        (tools / "rules").mkdir()
        (tools / "rules/replacements.txt").write_text("secret-host==>public-host\n")
        (tools / "rules/mailmap").write_text("Tester <tester@example.com> <tester@example.com>\n")
        (tools / "rules/private-paths.txt").write_text("tools/public/rules\ndocs\n")
        (tools / "checks").mkdir()
        (tools / "checks/public-remote.txt").write_text(f"# test\n{self.public_remote}\n")
        (tools / "checks/identifier-allow.txt").write_text("# none\n")
        (tools / "checks/public-documents.txt").write_text(
            "README.md\n" + "".join(f"tools/public/checks/{n}.txt\n" for n in (
                "public-remote", "identifier-allow", "public-documents")))
        (self.private / "README.md").write_text("# Lab\nRuns on secret-host.\n")
        (self.private / "docs").mkdir()
        (self.private / "docs/board.md").write_text("private board\n")
        self.git(self.private, "remote", "add", "origin", str(self.private_origin))
        self.commit("first", push=True)

    # --- helpers ---

    def git(self, cwd: Path, *args: str) -> str:
        result = sh("git", *args, cwd=cwd)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def commit(self, message: str, push: bool = False) -> None:
        self.git(self.private, "add", "-A")
        self.git(self.private, "commit", "--quiet", "-m", message)
        if push:
            self.git(self.private, "push", "--quiet", "origin", "main")

    def export(self) -> subprocess.CompletedProcess:
        return sh("tools/public/export_public.sh", cwd=self.private)

    def push(self, *args: str, force: bool = False) -> subprocess.CompletedProcess:
        env = {**ENV, "FORCE": "1"} if force else ENV
        return sh("tools/public/push_public.sh", *args, cwd=self.private, env=env)

    def built(self) -> str:
        result = self.export()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        if "origin" not in self.git(self.copy, "remote").split():
            self.git(self.copy, "remote", "add", "origin", str(self.public_remote))
        return self.git(self.copy, "rev-parse", "main")

    def public_main(self) -> str:
        result = sh("git", "rev-parse", "--verify", "--quiet", "main", cwd=self.public_remote)
        return result.stdout.strip()

    def published(self) -> str:
        copy_id = self.built()
        result = self.push(copy_id[:7])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return copy_id

    # --- build ---

    def test_build_scrubs_and_stamps(self):
        copy_id = self.built()
        self.assertFalse((self.copy / "docs").exists())
        self.assertIn("public-host", (self.copy / "README.md").read_text())
        stamp = (self.copy / ".git/public-export-stamp").read_text()
        self.assertIn(f"source={self.git(self.private, 'rev-parse', 'main')}", stamp)
        self.assertIn(f"copy={copy_id}", stamp)

    def test_build_fails_on_unlisted_document(self):
        self.built()
        before = self.git(self.copy, "rev-parse", "main")
        (self.private / "notes.md").write_text("my plan\n")
        self.commit("add notes")
        result = self.export()
        self.assertEqual(result.returncode, 1)
        self.assertIn("not on the approved list", result.stderr)
        self.assertIn("notes.md", result.stderr)
        self.assertEqual(self.git(self.copy, "rev-parse", "main"), before)

    def test_build_fails_on_document_deleted_again(self):
        (self.private / "data.csv").write_text("a,b\n1,2\n")
        self.commit("add data")
        (self.private / "data.csv").unlink()
        self.commit("remove data")
        result = self.export()
        self.assertEqual(result.returncode, 1)
        self.assertIn("data.csv", result.stderr)

    def test_build_fails_on_identifier_in_code_and_in_message(self):
        (self.private / "app.py").write_text(f"HOST = '{REAL_IP}'\n")
        self.commit("add app")
        result = self.export()
        self.assertEqual(result.returncode, 1)
        self.assertIn(f"ip address: {REAL_IP}", result.stderr)
        (self.private / "app.py").write_text("HOST = '127.0.0.1'\n")
        self.git(self.private, "add", "-A")
        self.git(self.private, "commit", "--quiet", "--amend", "-m", f"add app, ask {REAL_EMAIL}")
        result = self.export()
        self.assertEqual(result.returncode, 1)
        self.assertIn(f"email address: {REAL_EMAIL}", result.stderr)
        self.assertNotIn("ip address", result.stderr)

    # --- push ---

    def test_dry_run_pushes_nothing_then_confirm_pushes(self):
        copy_id = self.built()
        result = self.push()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"CONFIRM={copy_id[:7]}", result.stdout)
        self.assertEqual(self.public_main(), "")
        result = self.push("0000000")
        self.assertEqual(result.returncode, 1)
        self.assertIn("not this copy", result.stderr)
        self.assertEqual(self.public_main(), "")
        result = self.push(copy_id[:7])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.public_main(), copy_id)
        self.assertIn("already up to date", self.push().stdout)

    def test_update_lists_new_commits_documents_and_tags(self):
        self.published()
        (self.private / "app.py").write_text("X = 1\n")
        (self.private / "GUIDE.md").write_text("guide\n")
        docs = self.private / "tools/public/checks/public-documents.txt"
        docs.write_text(docs.read_text() + "GUIDE.md\n")
        self.commit("add app and guide", push=True)
        self.git(self.private, "tag", "deployed/2026-01-01")
        copy_id = self.built()
        result = self.push()
        self.assertIn("1 new commit(s), 1 new or moved deployed/* tag(s)", result.stdout)
        self.assertIn("documents new to the public copy:\n  GUIDE.md", result.stdout)
        result = self.push(copy_id[:7])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.public_main(), copy_id)
        self.assertIn("deployed/2026-01-01", self.git(self.public_remote, "tag"))

    def test_plain_git_push_is_refused_by_the_hook(self):
        self.built()
        for args in (("push", "origin", "main"), ("push", "--force", "origin", "main")):
            result = sh("git", *args, cwd=self.copy)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("make public-push", result.stderr)
        self.assertEqual(self.public_main(), "")

    def test_refuses_when_private_main_is_not_pushed(self):
        (self.private / "app.py").write_text("X = 1\n")
        self.commit("local only")
        copy_id = self.built()
        result = self.push(copy_id[:7])
        self.assertEqual(result.returncode, 1)
        self.assertIn("main and origin/main differ", result.stderr)

    def test_refuses_stale_build(self):
        copy_id = self.built()
        (self.private / "app.py").write_text("X = 1\n")
        self.commit("newer", push=True)
        result = self.push(copy_id[:7])
        self.assertEqual(result.returncode, 1)
        self.assertIn("Run make public-export", result.stderr)

    def test_refuses_copy_changed_after_build(self):
        self.built()
        (self.copy / "extra.py").write_text("X = 1\n")
        self.assertIn("uncommitted", self.push().stderr)
        self.git(self.copy, "add", "-A")
        self.git(self.copy, "commit", "--quiet", "-m", "by hand")
        result = self.push(self.git(self.copy, "rev-parse", "main")[:7])
        self.assertEqual(result.returncode, 1)
        self.assertIn("changed after the build", result.stderr)

    def test_refuses_wrong_remote_and_private_remote(self):
        copy_id = self.built()
        self.git(self.copy, "remote", "set-url", "origin", str(self.private_origin))
        result = self.push(copy_id[:7])
        self.assertEqual(result.returncode, 1)
        self.assertIn("expected", result.stderr)
        self.git(self.copy, "remote", "set-url", "origin", str(self.public_remote))
        self.git(self.copy, "remote", "set-url", "--push", "origin", str(self.private_origin))
        result = self.push(copy_id[:7])
        self.assertEqual(result.returncode, 1)
        self.assertIn("push URL", result.stderr)

    def test_refuses_preview_and_worktree(self):
        self.git(self.private, "branch", "side")
        result = sh("tools/public/export_public.sh", "side", cwd=self.private)
        self.assertEqual(result.returncode, 0, result.stderr)
        preview = self.copy.with_name("swing-trading-lab-preview")
        self.git(preview, "remote", "add", "origin", str(self.public_remote))
        result = sh("git", "push", "origin", "main", cwd=preview,
                    env={**ENV, "PUBLIC_PUSH_GUARD": "1"})
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.public_main(), "")
        self.built()
        tree = self.private.with_name("tree")
        self.git(self.private, "worktree", "add", "--quiet", str(tree), "side")
        result = sh("tools/public/push_public.sh", cwd=tree)
        self.assertEqual(result.returncode, 1)
        self.assertIn("not a worktree", result.stderr)

    def test_rule_change_needs_force(self):
        self.published()
        rules = self.private / "tools/public/rules/replacements.txt"
        rules.write_text("secret-host==>other-host\n")
        self.commit("change a rule", push=True)
        result = self.export()
        self.assertEqual(result.returncode, 1)
        self.assertIn("does not extend", result.stderr)
        shutil.move(str(self.copy), str(self.copy.with_name("old-copy")))
        copy_id = self.built()
        result = self.push(copy_id[:7])
        self.assertEqual(result.returncode, 1)
        self.assertIn("FORCE=1", result.stderr)
        self.assertNotEqual(self.public_main(), copy_id)
        result = self.push(copy_id[:7], force=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.public_main(), copy_id)


if __name__ == "__main__":
    unittest.main()
