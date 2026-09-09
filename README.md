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

This starts only the database, migrations and read API dependencies, not the
Paper worker. The UI runs at `http://127.0.0.1:5173`, with a local proxy to the
read API at `http://127.0.0.1:8001`. The development UI service is disabled unless
explicitly opted in by the local Compose overlay. It receives no provider keys.
Cloudflare Access verification and remote deployment are a later milestone;
do not expose this development service through Tunnel or a public port.

The initial UI connects research opportunities and the explicit “real-account
guidance not assessed” state. Checkpoint-correlated Paper positions and account totals are connected. Persisted
position prices, reports, daily history and production authentication remain pending. No sample
holdings or fake profits are shown when data is absent.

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
