# Swing Trading Assistant

Private research, autonomous Alpaca Paper experiments, and a read-only owner UI.
Live-account execution is not implemented. The frontend never holds provider keys.

## Repository

| Directory | Owns |
| --- | --- |
| [backend/](backend/README.md) | Python/FastAPI, strategies, workers, database migrations, backend tests and operating documents |
| [frontend/](frontend/README.md) | React/TypeScript/Vite, Tailwind/shadcn, TanStack Query, independent Node dependencies and build |
| [docs/](docs/12-ui-product-and-technical-design.md) | Shared UI product requirements, architecture and implementation scope |
| deploy/ | Shared deployment and host service configuration |

Compose, Make and ignored `.env` files stay at the repository root. Backend
containers run in `/app/backend`. The frontend consumes the versioned HTTP
contract; it does not import backend implementation or connect to PostgreSQL.

## Local development

Run commands below from this repository root. Docker is sufficient for backend
development; frontend development also needs Node 22.12+ (Node 24 LTS recommended).

```sh
make test
make lint
docker compose -f compose.yaml -f compose.ui-local.yaml up --build -d ui-api
npm --prefix frontend ci
npm --prefix frontend run dev
```

`make test-integration` rebuilds the test image and runs the full backend suite,
including both PostgreSQL integration groups, on an isolated internal network.
Each run creates and removes its own disposable database; ordinary development
data is untouched. The test-only PostgreSQL service uses temporary storage. Stop
it when finished with `docker compose stop integration-postgres`.

The UI command starts only the database and read API. It does not start the
Paper worker or migrate an existing database. For a new empty database, run
`docker compose run --rm migrate` explicitly before starting the UI. The UI runs at `http://127.0.0.1:5173`, with a local proxy to the
read API at `http://127.0.0.1:8001`. The development UI service is disabled unless
explicitly opted in by the local Compose overlay. It receives no provider keys.
Production Access verification and a separate Web/Tunnel configuration are
implemented in [deploy/ui](deploy/ui/README.md), but have not been deployed.
Do not expose this development service through Tunnel or a public port.

The four UI tabs connect checkpoint-correlated Paper holdings, research
opportunities and saved daily reports. Overview adds account totals, report
summaries, strategy, research funnel and system observations. Real-account
qualification remains explicitly `NOT_ASSESSED`. Broker marks and unrealized
P&L are retained for new checkpoints after migration 0030; historical records
remain unknown where those fields were never saved. No sample holdings or fake
profits are shown when data is absent. Local UI reads the local database, not
the cloud runtime; unavailable or stale evidence is displayed explicitly.

For a persistent local review, stop Vite and run
`docker compose -f compose.yaml -f compose.ui-local.yaml up --build -d ui-preview`.
This serves the compiled UI and read API together at `http://127.0.0.1:5173`
and restarts with Docker. It does not depend on an open terminal or change the
Paper worker. Rebuild it after code changes. Stop `ui-preview` before returning
to Vite development on the same port.

## Contracts and checks

```sh
make ui-contract
npm --prefix frontend run test
npm --prefix frontend run build
```

Pydantic and FastAPI generate the UI-only OpenAPI document; TypeScript types are
generated from it. Commit both generated files when the contract changes.
Backend execution coverage and release gates are described in the
[backend setup](backend/docs/setup/local-development.md) and
[safety scenario catalog](backend/docs/10-paper-safety-scenario-catalog.md).

No cloud runtime or notification settings are changed by local implementation.
Before deploying a migrated release, install the updated host service units
along with the release; the Python tools now live under `backend/scripts/`.

Never commit account data, reports, credentials, environment files or backups.
