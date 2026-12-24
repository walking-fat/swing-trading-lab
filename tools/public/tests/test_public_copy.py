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
IPV6 = ":".join(["2606", "4700", "", "6810", "85e5"])
AWS_KEY = "AKIA" + "Q3EGRT7XW2PLMN5V"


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
            "ip address": [f"host = '{REAL_IP}'", f"ssh ubuntu@{PRIVATE_IP}", f"allow {PRIVATE_IP}/32",
                           f"Host moved to {REAL_IP}.", f"was {REAL_IP}. Then", f"{REAL_IP}..."],
            "ipv6 address": [f"host {IPV6}", f"http://[{IPV6}]:80/", f"Moved to {IPV6}.",
                             f"{IPV6}: timeout", f"host:{IPV6}/64", IPV6.upper(),
                             ":".join(["2606", "4700", "1", "2", "3", "4", "5", "6"]),
                             "on " + "fd12:3456" + "::1", "on " + "fe80" + "::a1b2:c3d4"],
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
            "1,234,567.89", "id 4155550134", "version 1.2.3.4.5", "version 1.2.3.4.5.",
            "::1", "[::]:8000", "2001:db8::7", "fd00::/8", "at 08:00:00", "2026:12:24 08:00:00",
            "a[::2] b[1::2] c[2000::5] d[2000::] e[-3000::-1]", "std::vector<int>", "face::add(1)",
            "deadbeef::cafe", "2606abcd::x", "aa:bb:cc:dd:ee:ff", "SHA1 " + "2f:3a:" * 9 + "2f:3a",
            "2026-12-24T08:00:00+00:00", "3600:60:1",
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
        (tools / "rules/coauthors.txt").write_text("# none\n")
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

    def test_build_adds_listed_coauthor_lines(self):
        line = "Co-authored-by: Codex <noreply@openai.com>"
        first = self.git(self.private, "rev-parse", "main")
        (self.private / "README.md").write_text("# Lab\nSecond.\n")
        self.commit("second\n\nCo-Authored-By: Claude <noreply@anthropic.com>")
        second = self.git(self.private, "rev-parse", "main")
        (self.private / "README.md").write_text("# Lab\nThird.\n")
        self.commit("third")
        allow = self.private / "tools/public/checks/identifier-allow.txt"
        allow.write_text("".join(f"{value}\n" for value in (
            "noreply@openai.com", "noreply@anthropic.com")))
        rules = self.private / "tools/public/rules/coauthors.txt"
        rules.write_text(f"# test\n{first} {line}\n{second} {line}\n")
        self.commit("list the co-authors\n\nCo-Authored-By: Claude <noreply@anthropic.com>")
        self.built()
        bodies = self.git(self.copy, "log", "--reverse", "--format=%B%x00", "main").split("\x00")
        bodies = [body.strip() for body in bodies if body.strip()]
        self.assertEqual(bodies[0], f"first\n\n{line}")
        self.assertEqual(bodies[1], "second\n\nCo-Authored-By: Claude <noreply@anthropic.com>")
        self.assertEqual(bodies[2], "third")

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

    def merge_with(self, files: dict[str, str]) -> None:
        """A merge commit that brings in files neither of its parents has."""
        self.git(self.private, "checkout", "--quiet", "-b", "side")
        (self.private / "side.py").write_text("X = 1\n")
        self.commit("side")
        self.git(self.private, "checkout", "--quiet", "main")
        self.git(self.private, "merge", "--quiet", "--no-ff", "--no-commit", "side")
        for name, text in files.items():
            (self.private / name).write_text(text)
        self.commit("merge side", push=True)

    def test_build_fails_on_content_that_enters_in_a_merge(self):
        self.merge_with({"PLAN.md": f"Host {REAL_IP}, ask {REAL_EMAIL}\n"})
        result = self.export()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("  PLAN.md", result.stderr)
        self.assertIn(f"ip address: {REAL_IP}", result.stderr)
        self.assertIn(f"email address: {REAL_EMAIL}", result.stderr)
        self.assertFalse(self.copy.exists())

    def test_build_runs_gitleaks_on_content_that_enters_in_a_merge(self):
        self.merge_with({"conf.py": f'aws = "{AWS_KEY}"\n'})
        result = self.export()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("leaks found", result.stdout + result.stderr)

    def test_build_accepts_a_clean_merge(self):
        self.merge_with({"extra.py": "Y = 1\n"})
        self.built()

    def test_build_fails_on_account_id_without_punctuation(self):
        (self.private / "app.py").write_text(f'ACCOUNT = "{ACCOUNT_ID}"\n')
        self.commit("add app")
        result = self.export()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(f"broker account or key id: {ACCOUNT_ID}", result.stderr)

    def test_build_fails_on_address_at_the_end_of_a_sentence(self):
        (self.private / "app.py").write_text(f"# Host moved to {REAL_IP}.\n")
        self.commit("add app")
        result = self.export()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(f"ip address: {REAL_IP}", result.stderr)

    def test_build_reports_secret_files_on_a_long_list(self):
        for n in range(1500):
            (self.private / f"{n:04d}-{'x' * 80}.pem").write_text("none\n")
        self.commit("many files")
        result = self.export()
        self.assertEqual(result.returncode, 1)
        self.assertIn("a secret-type file is in the copy", result.stderr)

    def test_check_reads_every_kind_of_added_line(self):
        cases = {
            "plain text": f"HOST = '{REAL_IP}'\n".encode(),
            "binary": b"\0\1\2\n" + REAL_IP.encode() + b"\n\0",
            "utf-16": f"host {REAL_IP}\n".encode("utf-16"),
            "after a form feed": f"x = 1\f# {REAL_IP}\n".encode(),
            "after a carriage return": f"x = 1\r# {REAL_IP}\n".encode(),
            "looks like a file header": f"++ {REAL_IP}\n".encode(),
        }
        for name, content in cases.items():
            with self.subTest(name):
                (self.private / "app.py").write_bytes(content)
                self.commit("add app")
                result = sh(sys.executable, str(self.private / "tools/public/check_public.py"),
                            str(self.private), cwd=self.private)
                self.assertEqual(result.returncode, 1)
                self.assertRegex(result.stderr, f"ip address: {REAL_IP}   first in \\w+ app.py")
                self.git(self.private, "reset", "--quiet", "--hard", "HEAD~1")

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

    def test_first_push_with_a_long_commit_list(self):
        for n in range(60):
            self.git(self.private, "commit", "--quiet", "--allow-empty", "-m", f"{n} " + "x " * 1500)
        self.git(self.private, "push", "--quiet", "origin", "main")
        copy_id = self.built()
        result = self.push()
        self.assertEqual(result.returncode, 0, result.stdout[-300:] + result.stderr)
        self.assertIn("... 21 more", result.stdout)
        result = self.push(copy_id[:7])
        self.assertEqual(result.returncode, 0, result.stdout[-300:] + result.stderr)
        self.assertEqual(self.public_main(), copy_id)

    def test_dry_run_names_the_new_tags(self):
        self.git(self.private, "tag", "deployed/2026-01-01")
        self.published()
        self.git(self.private, "tag", "deployed/2026-01-02")
        self.built()
        result = self.push()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("tag(s)\n  deployed/2026-01-02\n", result.stdout)
        self.assertNotIn("deployed/2026-01-01", result.stdout)

    def test_refuses_tag_created_or_moved_after_the_build(self):
        self.git(self.private, "tag", "deployed/2026-01-01")
        (self.private / "app.py").write_text("X = 1\n")
        self.commit("second", push=True)
        copy_id = self.built()
        for args in (("tag", "-m", f"ask {REAL_EMAIL}", "deployed/by-hand"),
                     ("tag", "--force", "deployed/2026-01-01", "main")):
            with self.subTest(args[-1]):
                self.git(self.copy, *args)
                result = self.push(copy_id[:7])
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("tags of the copy changed after the build", result.stderr)
                self.assertEqual(self.public_main(), "")
                self.built()  # a new build puts the checked tags back
        result = self.push(copy_id[:7])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.git(self.public_remote, "tag"), "deployed/2026-01-01")

    def test_moved_public_tag_needs_force(self):
        self.git(self.private, "tag", "deployed/2026-01-01")
        self.published()
        (self.private / "app.py").write_text("X = 1\n")
        self.commit("second", push=True)
        self.git(self.private, "tag", "--force", "deployed/2026-01-01")
        copy_id = self.built()
        result = self.push(copy_id[:7])
        self.assertEqual(result.returncode, 1)
        self.assertIn("Published tag(s) moved", result.stderr)
        self.assertNotEqual(self.public_main(), copy_id)
        result = self.push(copy_id[:7], force=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.git(self.public_remote, "rev-parse", "deployed/2026-01-01"), copy_id)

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
