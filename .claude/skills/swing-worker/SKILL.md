---
name: swing-worker
description: Start, run and close out a swing-trading-assistant task worker (a subagent or owner-started worker session that does one assigned build or fix in its own worktree and reports back to the coordinator or the strategy audit). Use when the owner types /swing-worker, a brief says "follow swing-worker", a session is named "YYYY-MM-DD W-<n> ...", or a worker asks to wrap up so it can be archived.
---

# Swing task worker

Knowledge lives in the repo, not here. This skill only sets the order of steps. Roles: [CLAUDE.md](../../../CLAUDE.md) ("task worker / subagent").

## Start
1. Note who sent the task (the coordinator or the strategy audit) and report only to that session. Read the brief, then the handoff note or tracker row it names in [docs/handoff/](../../../docs/handoff/README.md) or [docs/reviews/](../../../docs/reviews/), and the owner-decisions entries it cites.
2. Confirm you are in your own worktree on your own branch (`git worktree list`, `git status -sb`), cut from current `main` unless the brief names another base.
3. Owner-started sessions: name yourself `YYYY-MM-DD W-<n> <short title>` (PT start date first; `<n>` from the brief or board row). Ask the owner to rename the session to match if the app has not.

## Running
- Do only the assigned task. Do not edit the board, owner-decisions or handoff notes, do not spawn sessions or threads, do not merge to main, and do not touch the host or deploy unless the brief explicitly says so.
- All worktrees share one docker compose project: before running suites that use it, get a compose hold from the coordinator (through the session that sent you), and release it after. Unit tests that need no compose run freely.
- Test what you change, and commit to your branch with the Co-Authored-By line from the session's system reminder.
- A new problem, a scope question or a strategy/sizing choice goes back to the sender; do not start or decide it. An owner approval counts only as the owner's own line in the coordinator thread.

## Close-out
1. Report to the sender in one message: branch, commits (SHA + subject), tests run and their results, anything not done or not verified, and new problems found.
2. The sender merges, reviews and releases; the coordinator removes the worktree and branch. Do not remove them yourself.
3. Print the archive line as the last line of the final message, exactly one of these:
   - `ARCHIVE: SAFE. Reported <branch> at <sha> to <sender>; nothing in flight.`
   - `ARCHIVE: NOT YET. <what is still running, uncommitted or unreported>.`
