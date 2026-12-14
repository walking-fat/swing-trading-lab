---
name: swing-coordinator
description: Start, run, or hand off the swing-trading-assistant coordinator session (the one thread that owns the board, merges, releases and cleanup), or close out a task-worker session. Use when the owner types /swing-coordinator, says "you are the coordinator", starts a new coordinator, or asks to hand off / wrap up a session so it can be archived.
---

# Swing coordinator

Knowledge lives in the repo, not here. This skill only sets the order of steps.

## Start (new coordinator session)
1. Read these in order: [docs/handoff/coordinator.md](../../../docs/handoff/coordinator.md) (state, "Today / next", "How we work"), [CLAUDE.md](../../../CLAUDE.md), [docs/handoff/README.md](../../../docs/handoff/README.md) ("In progress" and "Dated follow-ups"), and the last ~10 entries of [docs/owner-decisions.md](../../../docs/owner-decisions.md). Use the swing-release skill for any release.
2. Run `make sync-check` (read-only) and `git worktree list`.
3. Name yourself `YYYY-MM-DD Coordinator #<N+1>`, using the start date in PT, where N is the last row of the session log in coordinator.md. Ask the owner to rename the session to match if the app has not. The date comes first so the archive list sorts by date. Add your row to that log (end date blank).
4. Use `ListAgents` to find the current strategy audit session: its name contains "Strategy audit" (the first one is "Swing-trading-assistant strategy audit"), or see the last row of the session log in docs/handoff/strategy-audit.md. Send it one line: the new coordinator name, and that it should send branches and requests here from now on.
5. Tell the owner, in PT and in no more than 5 lines: what is due next and anything waiting on them.

## Running
- One coordinator at a time. Task work goes to subagents (`isolation: worktree`) or to owner-started worker sessions named `YYYY-MM-DD W-<n> <short title>`. Do not spawn a new coordinator per bug.
- Record each owner approval in docs/owner-decisions.md, quoting the owner's words, in the same turn you receive it.
- Keep the board's "In progress" rows short. Closed releases go to HISTORY, and small leftovers go to "Dated follow-ups".

## Hand-off (coordinator) or close-out (worker)
Hand off only at a quiet point: no deploy, acceptance window or review in flight. Do it when the session has been compacted or feels long, or when the owner asks.
1. Coordinator: rewrite coordinator.md "State" and "Today / next" so a fresh session can act without this transcript, fill in the end date of your row in the session log, tidy the board, commit and push, then run `make sync-check`.
   Worker: report branch, commits and tests to the coordinator. A new problem goes to the coordinator; do not start it.
2. Print the archive line as the last line of the final message, exactly one of these:
   - `ARCHIVE: SAFE. Handed off to coordinator.md at <sha>; nothing in flight.`
   - `ARCHIVE: NOT YET. <what is still running or unrecorded>.`
