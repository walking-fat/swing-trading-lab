# Swing Trading Assistant

Private research and autonomous Alpaca Paper experiments; the owner is informed by
email. Live-account execution is not implemented. The private UI was removed on
2026-09-28 (archive bundle: [architecture and operations](docs/architecture-and-operations.md#remote-and-backup)).

## Repository

| Directory | Owns |
| --- | --- |
| [backend/](backend/README.md) | Python/FastAPI, strategies, workers, database migrations, backend tests and operating documents |
| [docs/](docs/owner-decisions.md) | [Owner decisions](docs/owner-decisions.md), [architecture and operations](docs/architecture-and-operations.md), [handoff board](docs/handoff/README.md), [release history](docs/upgrade/HISTORY.md) |
| deploy/ | Host service units (`systemd/`) and the host release guard (`contract-o/recovery-tools/`) |
| tools/release/ | Tiered release workflow scripts and the standing authority |

Compose, Make and ignored `.env` files stay at the repository root. Backend
containers run in `/app/backend`.

## Local development

Run commands below from this repository root. Docker is sufficient.

```sh
make test
make test-integration
make lint
make release-test
```

`make test-integration` rebuilds the test image and runs the full backend suite,
including both PostgreSQL integration groups, on an isolated internal network.
Each run creates and removes its own disposable database; ordinary development
data is untouched. The test-only PostgreSQL service uses temporary storage. Stop
it when finished with `docker compose stop integration-postgres`.

Backend execution coverage and release gates are described in the
[backend setup](backend/docs/setup/local-development.md) and
[safety scenario catalog](backend/docs/10-paper-safety-scenario-catalog.md).
Releases follow `.claude/skills/swing-release` and
[tools/release/authority.md](tools/release/authority.md).

Never commit account data, reports, credentials, environment files or backups.
