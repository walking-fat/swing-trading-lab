# swing-trading-assistant: how sessions work together (Claude Code and Codex)

Autonomous Alpaca Paper lab plus manual advice for the owner. This file only points; each topic has one source of truth.

**Roles.** The **coordinator** is the one thread the owner designates. Only it edits the board, decides and runs releases, cleans up worktrees/branches/temp files, and runs `make sync-check` (read-only) before and after work.
The **strategy audit** is the one session that runs the two-model strategy reviews and sends docs branches to the coordinator to merge. Start it with `/swing-audit`. Its hand-off note is [docs/handoff/strategy-audit.md](docs/handoff/strategy-audit.md); the coordinator's is [docs/handoff/coordinator.md](docs/handoff/coordinator.md) (start with `/swing-coordinator`).
A **task worker / subagent** does only its assigned task in its own worktree and commits to its branch. It does not edit the board, spawn other sessions or threads, or deploy unless its prompt explicitly says so. It reports to the coordinator: branch, commits, tests. A new problem it finds is reported, not started.

**Sources of truth.**
- Decisions: [docs/owner-decisions.md](docs/owner-decisions.md)
- To-dos and in-progress work: [docs/handoff/README.md](docs/handoff/README.md)
- Release steps: [.claude/skills/swing-release/SKILL.md](.claude/skills/swing-release/SKILL.md)
- Authority: [tools/release/authority.md](tools/release/authority.md)
- How the system runs: [docs/architecture-and-operations.md](docs/architecture-and-operations.md)
- Public copy (what is private, when to publish): [.claude/skills/swing-public/SKILL.md](.claude/skills/swing-public/SKILL.md)

**Always.**
- Never deploy from a worktree; merge to `main` first.
- Commit messages and code on `main` go public. Owner quotes, dollar figures, results and strategy reasoning belong in `docs/`, not in a commit message or a code comment.
- One release at a time, outside US market hours.
- Close-out = merged + deployed (if code) + `make sync-check` clean + worktree/branch removed + board updated (coordinator).
