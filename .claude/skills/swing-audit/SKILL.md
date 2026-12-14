---
name: swing-audit
description: Start, run, or hand off the swing-trading-assistant strategy audit session (the one thread that runs the two-model strategy reviews with GPT, registers studies, reads results and records strategy decisions for the owner). Use when the owner types /swing-audit, says "you are the strategy audit", starts a new audit or strategy-decision session, pastes a GPT review reply, or asks to hand off / wrap up the audit session so it can be archived.
---

# Swing strategy audit

Knowledge lives in the repo, not here. This skill only sets the order of steps.

## Start (new audit session)
1. Read these in order: [docs/handoff/strategy-audit.md](../../../docs/handoff/strategy-audit.md) (state, "Waiting on", "Open work", "How we work"), [CLAUDE.md](../../../CLAUDE.md), the board row "Strategy-audit program" in [docs/handoff/README.md](../../../docs/handoff/README.md), the last ~10 entries of [docs/owner-decisions.md](../../../docs/owner-decisions.md), and the tracker rows named in "Open work" in [docs/reviews/2026-10-work-breakdown.md](../../../docs/reviews/2026-10-work-breakdown.md).
2. Run `git log --oneline -5 main`, `git worktree list` and `git branch --list 'docs/*' 'feat/*'` (all read-only). Do not run `make sync-check`; that is the coordinator's.
3. Name yourself `YYYY-MM-DD Strategy audit #<N+1>` (PT start date first, owner 2026-12-14), where N is the last row of the session log in strategy-audit.md. Ask the owner to rename the session to match if the app has not.
4. Use `ListAgents` to find the coordinator (a name containing "Coordinator"; if more than one is listed, the last row of the session log in docs/handoff/coordinator.md). Send it one line: the new audit name, and that merge confirmations and facts for the audit go here from now on.
5. Tell the owner, in PT and in no more than 5 lines: what is waited on, from whom, and anything the owner has to do.

## Running
- You are not the coordinator. Never deploy, never edit the board or owner-decisions, never touch the host or the production database. Send branches and requests to the coordinator and wait for its merge SHA.
- A pasted GPT reply: verify every reference it cites against main, adopt or counter point by point, write the outcome into the document and the tracker row on a `docs/*` branch, hand the branch to the coordinator, then give the owner the next note for GPT in a fenced `text` block.
- Design reviews, registrations and reads stay in this session. Builds go to Opus subagents (`isolation: worktree`) or to owner-started worker sessions named `YYYY-MM-DD W-<n> <short title>`. Bugs and releases go to the coordinator. Do not start a new audit session per task.
- Register before reading. Never compute two alternative rules to pick one. An owner approval counts only as the owner's own line in the coordinator thread.

## Hand-off (audit) or close-out (worker)
Hand off only at a quiet point: no subagent running, no compose hold, no half-recorded GPT reply. Do it when the session has been compacted or feels long, or when the owner asks.
1. Audit: rewrite strategy-audit.md "State", "Waiting on" and "Open work" so a fresh session can act without this transcript, add a row to the session log, commit on a `docs/*` branch and hand it to the coordinator.
   Worker: report branch, commits and tests to the audit. A new problem goes to the audit; do not start it.
2. Print the archive line as the last line of the final message, exactly one of these:
   - `ARCHIVE: SAFE. Handed off to strategy-audit.md at <sha>; nothing in flight.`
   - `ARCHIVE: NOT YET. <what is still running, unmerged or unrecorded>.`
