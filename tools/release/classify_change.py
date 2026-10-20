#!/usr/bin/env python3
"""Classify a git range into a release tier (T0 docs, T1 non-trading, T2 trading path).

Usage: classify_change.py <base> <head>   (or --files a b c for an explicit list)
Prints JSON {tier, files_by_tier, required_reviewers}.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import git  # noqa: E402

PKG = "backend/src/swing_trading_assistant/"
T2_GLOBS = [PKG + p for p in (
    "worker.py", "paper_worker_runtime.py", "execution/**", "strategy/**", "governor.py",
    "planning/**", "brokers/**", "persistence/**", "portfolio_policy.py",
    "paper_account_policy.py",
)] + ["backend/migrations/**", "compose*.yaml", "deploy/**",
       # Dependencies run inside every role, including the worker.
       "backend/pyproject.toml", "backend/Dockerfile", "backend/requirements*.lock"]
T0_GLOBS = ["docs/**", "**/*.md", ".claude/**", "tools/release/**"]
REVIEWERS = {"T0": 0, "T1": 1, "T2": 2}
ORDER = ["T0", "T1", "T2"]


def glob_regex(pattern: str) -> re.Pattern:
    """Translate a path glob: ** spans directories, * and ? stay within one segment."""
    out = []
    i = 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out) + r"\Z")


_T2 = [glob_regex(p) for p in T2_GLOBS]
_T0 = [glob_regex(p) for p in T0_GLOBS]


def tier_of(path: str) -> str:
    # Trading path wins over the docs rule (e.g. a deploy/**/*.md stays T2).
    if any(r.match(path) for r in _T2):
        return "T2"
    if any(r.match(path) for r in _T0):
        return "T0"
    return "T1"


def classify(files: list[str]) -> dict:
    by_tier: dict[str, list[str]] = {t: [] for t in ORDER}
    for f in sorted(set(files)):
        by_tier[tier_of(f)].append(f)
    tier = "T0"
    for t in ORDER:
        if by_tier[t]:
            tier = t
    return {"tier": tier, "files_by_tier": by_tier, "required_reviewers": REVIEWERS[tier]}


def changed_files(base: str, head: str) -> list[str]:
    # --no-renames so both the old and new path of a move are classified.
    out = git("diff", "--name-only", "--no-renames", f"{base}..{head}")
    return [line for line in out.splitlines() if line.strip()]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("base", nargs="?")
    parser.add_argument("head", nargs="?", default="HEAD")
    parser.add_argument("--files", nargs="+", help="classify explicit paths instead of a range")
    args = parser.parse_args(argv)
    if args.files:
        files = args.files
    elif args.base:
        files = changed_files(args.base, args.head)
    else:
        parser.error("need <base> [<head>] or --files")
    result = classify(files)
    if not args.files:
        result["range"] = f"{args.base}..{args.head}"
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
