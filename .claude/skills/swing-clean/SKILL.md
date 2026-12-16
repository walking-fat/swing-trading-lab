---
name: swing-clean
description: Periodic local cleanup of the swing-trading-assistant checkout (every couple of weeks, owner-run). Surveys worktrees, branches, caches, backups/, .release archives, scripts and docs, proposes a removal list, and deletes only what the owner approves. Use when the owner types /swing-clean or asks to clean up the local folder, temp files, old worktrees or unused scripts.
---

# Local cleanup

Survey first, delete second. Nothing is removed without the owner's yes in chat, item by item (one question listing the candidates is fine). Rules this skill follows, not restates: roles in [CLAUDE.md](../../../CLAUDE.md), retention in [docs/architecture-and-operations.md](../../../docs/architecture-and-operations.md) ("Remote and backup", "never deleted as doc cleanup") and the `.release` rule in step 9 of [swing-release](../swing-release/SKILL.md).

## 1. Survey (read-only)

Run from the main checkout on `main`:

- `make sync-check`: its `worktrees` section classifies each worktree/branch (merged-and-removable, unmerged, no worktree).
- `git worktree list`, `git branch -vv`, `git branch --merged main`, `git stash list`, `git worktree prune --dry-run -v`.
- `git status --short --ignored` for untracked and ignored local files.
- Caches: `find . -path ./.git -prune -o -path ./.claude/worktrees -prune -o \( -name __pycache__ -o -name .pytest_cache -o -name .mypy_cache -o -name .ruff_cache -o -name .DS_Store -o -name '*.orig' -o -name '*.rej' -o -name '*.tmp' \) -print`.
- `backups/`: for each entry, `git grep -l -- <name>`; an entry nothing cites is a candidate.
- `.release/`: count `archive-*-deployed` folders.
- Scripts (`backend/scripts/*.py`, `tools/release/*.py`): `git grep -l -- <stem>` excluding the file itself and `docs/upgrade/HISTORY.md`. A script used only by its own test is a candidate to *report*, not delete (read its docstring; host-run tools are often only cited in docs).
- Docs (`docs/**/*.md`, `backend/docs/**/*.md`): report files no other file links to. Review notes are evidence; propose a link from HISTORY or the board rather than deletion.

## 2. Classify

**Safe to propose for deletion**
- Caches listed above (always regenerable).
- A worktree plus branch that sync-check marks merged-and-removable, if no live session is using it: check the folder's last change time and the board's in-progress lines; if it changed today, ask before removing.
- Unreferenced `backups/` entries (owner rule 2026-10-05).
- `.release/archive-*` beyond the newest five plus the current rollback baseline: move to `~/.Trash`, never `rm`.

**Ask, default keep**
- Unmerged branches or worktrees (paused tasks such as T10, reference branches the board names as "owner's call").
- Scripts or docs with no references (dead code goes out inside the next quiet release that touches those files, never as its own release).

**Never touch**
- `.env*`, `.claude/settings.local.json`, `backend/.running-freeze.txt` (release tooling reads it).
- `backups/` entries cited by any doc, including `archive-tags-*.bundle`, `core-data`, `overlays`, `sector-data`, `sector-rotation`, `etf-data`, `etf-trend`, `t9-*`.
- Docker image tag `swing-trading-assistant-test:c2-registration` (C2 registration image): never remove, re-tag or `docker system prune -a` while C2 is open (board).
- `deployed/*` tags, `origin/main`, history (no rewrite, no force-push).
- Anything on the Paper host. This skill is local only.

## 3. Confirm, then apply

Ask the owner one question with the candidate list, each with path, size, why it is a candidate and whether it is recoverable (in git / regenerable / permanent). Then:

- Worktree: `git worktree remove <path>` then `git branch -d <branch>` (`-d`, not `-D`; if it refuses, stop and ask).
- Local untracked files: delete regenerable ones; move anything else to `~/.Trash`.
- Run `make sync-check` again and report what changed and what is still flagged (kept items will stay flagged; that is expected).

## 4. Hand-off

Removing worktrees or branches and editing the board belong to the coordinator. If this session is not the coordinator, either leave those items in the report or, with the owner's yes, do them and tell the coordinator in one line which board lines now need updating. Committed file deletions (scripts, docs) go through a branch and the coordinator's merge, not straight to `main`.
