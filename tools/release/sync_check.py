#!/usr/bin/env python3
"""Read-only sync check: is everything merged, pushed, deployed, healthy and cleaned up?

Usage: sync_check.py [--no-fetch] [--no-host]   (make sync-check)

Reports local main vs origin/main, the newest deployed/* tag vs the host role markers,
runtime code on main that is not deployed, host health, host schema vs the migration head
on main, every worktree/branch with its status, and the board's "In progress" rows.
Exit 0 when everything is in sync, 1 otherwise. Changes nothing except `git fetch`
updating remote-tracking refs. Coordinator runs it before and after work (CLAUDE.md).
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _common  # noqa: E402
import capture_baseline  # noqa: E402

REPO = _common.REPO
MAIN = "main"
ROLES = ("api", "planner", "worker", "advisor", "governor", "notifier", "host-monitor", "release")
RUNTIME_PATHS = ("backend/src", "backend/scripts", "backend/migrations", "backend/Dockerfile",
                 "compose.yaml", "compose.cloud-paper.yaml", "deploy")
# Host-only scripts (health timer, backup) never run inside a role container; they are
# tracked by the host-monitor marker, so a scripts-only release does not age the roles.
HOST_ONLY_PATHS = ("backend/scripts",)
CONTAINER_ROLES = ("api", "planner", "worker", "advisor", "governor", "notifier")
MIGRATIONS = "backend/migrations/versions"
BOARD = "docs/handoff/README.md"
HEALTH_MAX_AGE_S = 10 * 60
EMPTY_CELLS = {"", "-", "—", "(none)", "none"}


# --- seams (tests monkeypatch these) -------------------------------------------------

def run(*args: str, cwd: Path | None = None) -> tuple[int, str]:
    """Run one git command; returns (exit code, stdout)."""
    result = subprocess.run(["git", *args], cwd=cwd or REPO, capture_output=True, text=True,
                            check=False)
    return result.returncode, result.stdout if result.returncode == 0 else result.stderr


def git(*args: str, cwd: Path | None = None) -> str:
    code, out = run(*args, cwd=cwd)
    if code != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {out.strip()[:300]}")
    return out


def fetch() -> None:
    git("fetch", "--quiet", "origin")


def remote_has_tag(tag: str) -> bool:
    return bool(git("ls-remote", "--tags", "origin", f"refs/tags/{tag}").strip())


def host_snapshot() -> dict:
    """Markers, schema and last health sample via the read-only baseline command."""
    return capture_baseline.parse(_common.ssh(capture_baseline.FULL_CMD, timeout=120))


# --- report --------------------------------------------------------------------------

class Section:
    def __init__(self, name: str) -> None:
        self.name = name
        self.ok = True
        self.lines: list[str] = []

    def bad(self, line: str) -> None:
        self.ok = False
        self.lines.append(line)

    def info(self, line: str) -> None:
        self.lines.append(line)


def short(sha: str | None) -> str:
    return (sha or "?")[:7]


def resolve(ref: str) -> str | None:
    code, out = run("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    return out.strip() if code == 0 and out.strip() else None


def runtime_files(old: str, new: str, role: str | None = None) -> list[str]:
    files = [f for f in git("diff", "--name-only", old, new, "--", *RUNTIME_PATHS).splitlines() if f]
    if role in CONTAINER_ROLES:
        files = [f for f in files if not f.startswith(HOST_ONLY_PATHS)]
    return files


# --- checks --------------------------------------------------------------------------

def check_remote(do_fetch: bool) -> Section:
    s = Section("remote")
    if do_fetch:
        try:
            fetch()
        except RuntimeError as exc:
            s.bad(f"fetch failed, using cached origin/main: {exc}")
    local, remote = resolve(MAIN), resolve(f"origin/{MAIN}")
    if not local or not remote:
        s.bad(f"cannot resolve {MAIN} ({short(local)}) or origin/{MAIN} ({short(remote)})")
        return s
    if local == remote:
        s.info(f"{MAIN} {short(local)} = origin/{MAIN}")
        return s
    ahead, behind = git("rev-list", "--left-right", "--count",
                        f"{MAIN}...origin/{MAIN}").split()
    s.bad(f"{MAIN} {short(local)} vs origin/{MAIN} {short(remote)}: "
          f"{ahead} ahead (push), {behind} behind (pull)")
    return s


def newest_tag() -> tuple[str | None, str | None]:
    tags = git("tag", "-l", "deployed/*", "--sort=-refname", "--sort=-creatordate").split()
    return (tags[0], resolve(tags[0])) if tags else (None, None)


def check_deploy(tag: str | None, tag_sha: str | None, snap: dict | None,
                 check_remote_tag: bool) -> Section:
    s = Section("deploy")
    if not tag or not tag_sha:
        s.bad("no deployed/* tag")
        return s
    s.info(f"newest tag {tag} -> {short(tag_sha)}")
    if run("merge-base", "--is-ancestor", tag_sha, MAIN)[0] != 0:
        s.bad(f"{tag} is not on {MAIN}")
    if check_remote_tag:
        try:
            if not remote_has_tag(tag):
                s.bad(f"{tag} not pushed to origin")
        except RuntimeError as exc:
            s.bad(f"cannot list origin tags: {exc}")
    if snap is None:
        return s
    markers = dict(snap.get("markers") or {})
    for role in ROLES:
        value = markers.pop(role, None)
        if not value:
            s.bad(f"{role}: marker missing")
        elif value == tag_sha:
            s.info(f"{role}: {short(value)} = tag")
        elif not resolve(value):
            s.bad(f"{role}: {short(value)} unknown commit (not in this repo)")
        elif not runtime_files(value, tag_sha, role):
            s.info(f"{role}: {short(value)} (no runtime change up to tag)")
        else:
            s.bad(f"{role}: {short(value)} behind tag (runtime code differs)")
    if markers:
        s.info("other markers: " + ", ".join(f"{k}={short(v) if len(v) == 40 else v}"
                                            for k, v in sorted(markers.items())))
    return s


def check_runtime(tag_sha: str | None) -> Section:
    s = Section("runtime")
    if not tag_sha:
        s.bad("no deployed tag to compare")
        return s
    files = runtime_files(tag_sha, MAIN)
    if not files:
        s.info(f"no runtime-code change between tag and {MAIN}")
        return s
    s.bad(f"{len(files)} runtime file(s) on {MAIN} not deployed:")
    for f in files[:20]:
        s.info(f"  {f}")
    if len(files) > 20:
        s.info(f"  ... {len(files) - 20} more")
    return s


def check_health(snap: dict | None, now: datetime) -> Section:
    s = Section("health")
    if snap is None:
        s.bad("host not checked")
        return s
    health = snap.get("health") or {}
    status, at = health.get("status", "missing"), health.get("line_time")
    line = f"status {status}, last sample {at or '-'}"
    if status != "healthy":
        s.bad(line)
    else:
        s.info(line)
    for key in ("failed", "warnings"):
        if health.get(key):
            s.info(f"{key}: {health[key]}")
    if at:
        age = (now - datetime.fromisoformat(at)).total_seconds()
        if age > HEALTH_MAX_AGE_S:
            s.bad(f"last health sample is {int(age // 60)} min old (timer stalled?)")
    return s


def schema_head(sources: dict[str, str]) -> str | None:
    """Head revision of an alembic chain given {filename: source}."""
    revs, downs = set(), set()
    for text in sources.values():
        rev = re.search(r'^revision\s*=\s*["\']([^"\']+)', text, re.MULTILINE)
        down = re.search(r'^down_revision\s*=\s*["\']([^"\']+)', text, re.MULTILINE)
        if rev:
            revs.add(rev.group(1))
        if down:
            downs.add(down.group(1))
    heads = sorted(revs - downs)
    return heads[0] if len(heads) == 1 else (", ".join(heads) or None)


def repo_schema_head(ref: str = MAIN) -> str | None:
    names = [n for n in git("ls-tree", "--name-only", f"{ref}:{MIGRATIONS}").split()
             if n.endswith(".py")]
    return schema_head({n: git("show", f"{ref}:{MIGRATIONS}/{n}") for n in names})


def check_schema(snap: dict | None) -> Section:
    s = Section("schema")
    head = repo_schema_head()
    if snap is None:
        s.bad(f"host not checked; {MAIN} head {head}")
        return s
    host = snap.get("schema_revision")
    if host == head:
        s.info(f"host {host} = {MAIN} head")
    else:
        s.bad(f"host {host} vs {MAIN} head {head}")
    return s


def parse_worktrees(porcelain: str) -> list[dict]:
    out: list[dict] = []
    for block in porcelain.strip().split("\n\n"):
        entry: dict = {}
        for line in block.splitlines():
            key, _, value = line.partition(" ")
            if key == "worktree":
                entry["path"] = value
            elif key == "branch":
                entry["branch"] = value.replace("refs/heads/", "", 1)
            elif key in ("detached", "locked", "prunable", "bare"):
                entry[key] = True
        if entry.get("path"):
            out.append(entry)
    return out


def check_worktrees() -> Section:
    s = Section("worktrees")
    trees = parse_worktrees(git("worktree", "list", "--porcelain"))
    by_branch = {t["branch"]: t for t in trees if t.get("branch")}
    branches = git("for-each-ref", "--format=%(refname:short)", "refs/heads").split()
    merged = set(git("branch", "--merged", MAIN, "--format=%(refname:short)").split())

    def dirty(tree: dict) -> bool | None:
        path = Path(tree["path"])
        if tree.get("prunable") or not path.exists():
            return None
        return bool(git("status", "--porcelain", cwd=path).strip())

    main_tree = by_branch.get(MAIN)
    if main_tree and dirty(main_tree):
        s.bad(f"{MAIN} checkout {main_tree['path']}: dirty")
    for branch in sorted(b for b in branches if b != MAIN):
        tree = by_branch.get(branch)
        where = f" @ {tree['path']}" if tree else " (no worktree)"
        state = dirty(tree) if tree else False
        if state is None:
            status = "worktree missing (prune)"
        elif state:
            status = "dirty"
        elif branch in merged:
            status = "merged-and-removable"
        else:
            ahead = git("rev-list", "--count", f"{MAIN}..{branch}").strip()
            status = f"unmerged ({ahead} commit(s) ahead)"
        s.bad(f"{branch}: {status}{where}")
    for tree in trees:
        if tree.get("detached"):
            s.bad(f"detached worktree @ {tree['path']}")
    if s.ok:
        s.info(f"only {MAIN}")
    return s


def in_progress_rows(board: str) -> list[str]:
    rows, inside = [], False
    for line in board.splitlines():
        if line.startswith("## "):
            inside = line[3:].strip().lower() == "in progress"
            continue
        if not inside or not line.startswith("|"):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if set("".join(cells)) <= set("-: ") or cells[0].lower() == "task":
            continue  # separator or header
        if all(c.lower() in EMPTY_CELLS for c in cells):
            continue
        rows.append(" | ".join(cells))
    return rows


def check_board() -> Section:
    s = Section("board")
    code, text = run("show", f"{MAIN}:{BOARD}")
    if code != 0:
        text = (REPO / BOARD).read_text()
    rows = in_progress_rows(text)
    for row in rows:
        s.bad(f"in progress: {row}")
    if not rows:
        s.info("no In-progress rows")
    return s


# --- main ----------------------------------------------------------------------------

def collect(do_fetch: bool = True, do_host: bool = True,
            now: datetime | None = None) -> list[Section]:
    now = now or datetime.now(timezone.utc)
    sections = [check_remote(do_fetch)]
    snap: dict | None = None
    host_error = None
    if do_host:
        try:
            snap = host_snapshot()
        except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
            host_error = str(exc)
    tag, tag_sha = newest_tag()
    sections.append(check_deploy(tag, tag_sha, snap, do_fetch))
    if host_error or not do_host:
        sections[-1].bad(f"host not checked: {host_error or '--no-host'}")
    checks: list[Callable[[], Section]] = [
        lambda: check_runtime(tag_sha), lambda: check_health(snap, now),
        lambda: check_schema(snap), check_worktrees, check_board]
    for check in checks:
        sections.append(check())
    return sections


def render(sections: list[Section], now: datetime) -> str:
    out = [f"sync-check {now.isoformat(timespec='seconds')} (read-only)"]
    for s in sections:
        out.append(f"[{'OK' if s.ok else '!!'}] {s.name}")
        out.extend(f"     {line}" for line in s.lines)
    bad = [s.name for s in sections if not s.ok]
    out.append("RESULT: IN SYNC" if not bad else f"RESULT: OUT OF SYNC ({', '.join(bad)})")
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--no-fetch", action="store_true", help="skip git fetch / ls-remote")
    parser.add_argument("--no-host", action="store_true", help="skip SSH (reports not in sync)")
    args = parser.parse_args(argv)
    now = datetime.now(timezone.utc)
    sections = collect(not args.no_fetch, not args.no_host, now)
    print(render(sections, now))
    return 0 if all(s.ok for s in sections) else 1


if __name__ == "__main__":
    raise SystemExit(main())
