#!/usr/bin/env python3
"""Checks on a built public copy that the fixed rule files cannot make.

Usage: check_public.py <public-copy-repo> [--checks DIR] [--new-since REF]

Called by export_public.sh on the fresh copy before anything is written. Two checks, over
every commit in the copy (file names, added lines, commit and tag messages). A merge commit
is compared with each of its parents, so content that enters in the merge itself is read
too, and the files at main are read once more as a whole:

  documents    every file that is not plain code or config must be listed in
               checks/public-documents.txt. A new document, data file, image or unknown
               file type fails the build until the owner approves it and it is listed.
  identifiers  no IP address, email address, cloud account id, broker account or key id,
               phone number, key fingerprint or personal host or home path, unless the
               value is listed in checks/identifier-allow.txt.

--new-since REF only lists the documents added after REF (for the push summary); it
checks nothing. Exit 0 clean, 1 findings, 2 usage or setup error. Changes nothing.
"""
from __future__ import annotations

import argparse
import ipaddress
import re
import secrets
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent

# Plain code and config: these file types go public without a listing.
CODE_SUFFIXES = {
    ".py", ".pyi", ".ts", ".tsx", ".js", ".jsx", ".css", ".sh", ".sql", ".toml", ".ini",
    ".cfg", ".lock", ".mako", ".typed", ".service", ".timer", ".yaml", ".yml",
}
CODE_NAMES = {"Dockerfile", "Makefile", ".gitignore", ".dockerignore"}

# Address blocks that identify nobody: loopback, "any", the documentation ranges and
# the bare start of the reserved IPv6 blocks.
SAFE_NETWORKS = [ipaddress.ip_network(n) for n in (
    "0.0.0.0/32", "127.0.0.0/8", "192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24",
    "255.255.255.255/32", "::1/128", "2001:db8::/32", "3fff::/20", "fc00::/128",
    "fd00::/128", "fe80::/128")]
SAFE_EMAIL_DOMAINS = ("example.com", "example.org", "example.net", "users.noreply.github.com")
SAFE_EMAIL_SUFFIXES = (".example", ".test", ".invalid", ".localhost")
SAFE_AWS_ACCOUNTS = {"000000000000", "111111111111", "123456789012"}
SAFE_HOME_USERS = {"owner", "ubuntu", "runner", "app", "user", "username", "you", "me"}

PATTERNS: dict[str, re.Pattern[str]] = {
    # A full stop may follow (end of a sentence), a fifth number may not (a version).
    "ip address": re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?!\w|\.\d|/\d)"
                             r"|(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?=/\d{1,2}(?!\d))"),
    # Only the blocks in use: global (2xxx, 3xxx), private (fc, fd) and link-local (fe8 to
    # feb). Times, slices, "::" in code and colon-separated hashes do not start that way.
    "ipv6 address": re.compile(r"(?<![\w.])(?:[23][0-9a-f]{3}|f[cd][0-9a-f]{2}|fe[89ab][0-9a-f])"
                               r"(?::[0-9a-f]{1,4})*(?:::(?:[0-9a-f]{1,4}(?::[0-9a-f]{1,4})*)?)?"
                               r"(?!\w|:\w)", re.IGNORECASE),
    "host name with an address": re.compile(r"\b(?:ip|ec2)-\d{1,3}-\d{1,3}-\d{1,3}-\d{1,3}\b"),
    # Starts on a letter or digit, so a diff line "+@pytest.fixture" is not an address.
    "email address": re.compile(r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9][A-Za-z0-9._%+-]*"
                                r"@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}"),
    "cloud account id": re.compile(r"arn:aws[a-z-]*:[^:\s]*:[^:\s]*:(\d{12})\b"
                                   r"|\b(\d{12})\.dkr\.ecr\b"),
    "broker account or key id": re.compile(r"\b(?:PA[0-9][A-Z0-9]{9}|[PAC]K[A-Z0-9]{18})\b"),
    "phone number": re.compile(r"(?<![\w.+-])(?:\+1[ .-]?)?(?:\(\d{3}\) ?|\d{3}[.-])"
                               r"\d{3}[.-]\d{4}(?![\w-])"),
    "key fingerprint": re.compile(r"\bSHA256:[A-Za-z0-9+/]{43}\b"),
    "access host name": re.compile(r"\b[a-z0-9-]+\.(?:cloudflareaccess\.com|trycloudflare\.com"
                                   r"|ts\.net)\b"),
    "home folder": re.compile(r"(?:/Users|/home)/([A-Za-z0-9._-]+)"),
}


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, check=False)
    if result.returncode != 0:
        error = result.stderr.decode(errors="replace").strip()[:300]
        raise RuntimeError(f"git {' '.join(args)} failed: {error}")
    # Decoded here, not with text=True: that would turn a lone carriage return into a new line.
    return result.stdout.decode(errors="replace")


def read_list(path: Path) -> set[str]:
    if not path.is_file():
        raise RuntimeError(f"check list is missing: {path}")
    return {line.strip() for line in path.read_text().splitlines()
            if line.strip() and not line.lstrip().startswith("#")}


# --- private paths (shared with tools/release/sync_check.py) --------------------------

def private_matcher(rules_file: Path):
    """Return is_private(path) for a private-paths.txt file (plain prefixes and regex: lines)."""
    plain, patterns = [], []
    for rule in read_list(rules_file):
        if rule.startswith("regex:"):
            patterns.append(re.compile(rule[len("regex:"):]))
        else:
            plain.append(rule.rstrip("/"))

    def is_private(path: str) -> bool:
        return (any(path == p or path.startswith(p + "/") for p in plain)
                or any(p.match(path) for p in patterns))
    return is_private


# --- documents ------------------------------------------------------------------------

def is_code(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    if name in CODE_NAMES:
        return True
    # A dotfile such as ".env.example" has no code suffix of its own.
    return not name.startswith(".") and Path(name).suffix.lower() in CODE_SUFFIXES


def unlisted_documents(paths: set[str], approved: set[str]) -> list[str]:
    return sorted(p for p in paths if not is_code(p) and p not in approved)


def history_paths(repo: Path, rev_range: str = "--all") -> set[str]:
    out = git(repo, "log", rev_range, "--diff-merges=separate", "--name-only", "--format=", "-z")
    return {path for path in out.split("\0") if path}


def all_paths(repo: Path) -> set[str]:
    tree = git(repo, "ls-tree", "-r", "-z", "--name-only", "main")
    return history_paths(repo) | {path for path in tree.split("\0") if path}


# --- identifiers ----------------------------------------------------------------------

def _safe(kind: str, match: re.Match[str]) -> bool:
    value = match.group(0)
    if kind in ("ip address", "ipv6 address"):
        if re.fullmatch(r"\d+(?:::\d*)?", value):
            return True  # a plain number or a slice such as [2000::5]
        try:
            address = ipaddress.ip_address(value)
        except ValueError:
            return True  # a version, a number or a hash, not an address
        return any(address in net for net in SAFE_NETWORKS)
    if kind == "host name with an address":
        return value in {"ip-10-0-0-10"}
    if kind == "email address":
        domain = value.rsplit("@", 1)[1].lower()
        return domain in SAFE_EMAIL_DOMAINS or domain.endswith(SAFE_EMAIL_SUFFIXES)
    if kind == "cloud account id":
        return (match.group(1) or match.group(2)) in SAFE_AWS_ACCOUNTS
    if kind == "access host name":
        return value.startswith("example")
    if kind == "home folder":
        return match.group(1) in SAFE_HOME_USERS
    return False


def scan_text(text: str, allowed: set[str]) -> list[tuple[str, str]]:
    """Every (kind, value) in text that is neither safe by rule nor on the allow list."""
    found = []
    for kind, pattern in PATTERNS.items():
        for match in pattern.finditer(text):
            value = match.group(0)
            if value not in allowed and not _safe(kind, match):
                found.append((kind, value))
    return found


def added_lines(patch: str):
    """(path, line) for every added line of a patch made with -U0."""
    path, in_hunk = "?", False
    # Not splitlines(): that also breaks at a form feed, and the rest would lose its "+".
    for line in patch.split("\n"):
        if line.startswith("diff --git "):
            path, in_hunk = "?", False
        elif line.startswith("@@ "):
            in_hunk = True
        elif in_hunk and line.startswith("+"):
            yield path, line[1:].replace("\0", "")  # UTF-16 text has a NUL in every character
        elif not in_hunk and line.startswith("+++ "):
            path = line[4:].removeprefix("b/")


def history_findings(repo: Path, allowed: set[str], paths: set[str]) -> dict[tuple[str, str], str]:
    """{(kind, value): where first seen} over messages, names and added lines of every commit."""
    findings: dict[tuple[str, str], str] = {}
    seen: set[str] = set()  # a merge repeats the lines of its branch, once per parent

    def note(text: str, where: str) -> None:
        if text not in seen:
            seen.add(text)
            for key in scan_text(text, allowed):
                findings.setdefault(key, where)

    # Random, so that no file or message can contain them.
    start, end = f"<{secrets.token_hex(16)}>", f"<{secrets.token_hex(16)}>"
    patch_options = ("--no-color", "--text", "--no-textconv", "--no-ext-diff", "-U0")
    log = git(repo, "log", "--all", "--reverse", "-p", "--diff-merges=separate", *patch_options,
              f"--format={start}%h%n%an <%ae>%n%cn <%ce>%n%B{end}")
    for block in log.split(start)[1:]:
        head, _, patch = block.partition(end)
        commit, _, message = head.partition("\n")
        note(message, f"{commit} (commit message)")
        for path, line in added_lines(patch):
            note(line, f"{commit} {path}")
    empty_tree = git(repo, "hash-object", "-t", "tree", "/dev/null").strip()
    for path, line in added_lines(git(repo, "diff", *patch_options, empty_tree, "main")):
        note(line, f"main {path}")
    tags = git(repo, "for-each-ref", "refs/tags", f"--format={start}%(refname:short){end}"
               "%(taggername) %(taggeremail)%0a%(contents)")
    for block in tags.split(start)[1:]:
        name, _, body = block.partition(end)
        note(f"{name}\n{body}", f"tag {name}")
    for path in paths:
        note(path, f"file name {path}")
    return findings


# --- main -----------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("repo", type=Path)
    parser.add_argument("--checks", type=Path, default=HERE / "checks")
    parser.add_argument("--new-since", metavar="REF")
    args = parser.parse_args(argv)
    try:
        if args.new_since:
            old = history_paths(args.repo, args.new_since)
            new = history_paths(args.repo, f"{args.new_since}..HEAD") - old
            for path in sorted(p for p in new if not is_code(p)):
                print(path)
            return 0
        approved = read_list(args.checks / "public-documents.txt")
        allowed = read_list(args.checks / "identifier-allow.txt")
        paths = all_paths(args.repo)
        unlisted = unlisted_documents(paths, approved)
        findings = history_findings(args.repo, allowed, paths)
    except RuntimeError as exc:
        print(f"check: {exc}", file=sys.stderr)
        return 2
    if unlisted:
        print(f"check: {len(unlisted)} file(s) that are not plain code are not on the approved "
              "list (tools/public/checks/public-documents.txt). Each needs the owner's yes:",
              file=sys.stderr)
        for path in unlisted:
            print(f"  {path}", file=sys.stderr)
    if findings:
        print(f"check: {len(findings)} identifier(s) in the copy. Remove each at the source, "
              "or add a harmless one to tools/public/checks/identifier-allow.txt:",
              file=sys.stderr)
        for (kind, value), where in sorted(findings.items()):
            print(f"  {kind}: {value}   first in {where}", file=sys.stderr)
    return 1 if unlisted or findings else 0


if __name__ == "__main__":
    raise SystemExit(main())
