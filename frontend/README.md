# Swing Notes UI

React + TypeScript + Vite, Tailwind + shadcn/ui, React Router and TanStack Query.
Node is used for development/build/test tools; FastAPI owns the application API.

Run `npm ci` and `npm run dev` from this directory. Start the local read API
using the repository root README first. The development server listens only on
loopback and proxies `/api/v1` to `127.0.0.1:8001`; it does not proxy operational
`/review` or `/advisor` endpoints. Do not publish a Vite development server.

Implemented routes: `/`, `/positions`, `/opportunities`, `/daily` and
`/daily/:sessionDate`. Full lists show 20 rows per page.
Homepage positions and opportunities show five rows. Holdings preserve checkpoint
freshness, account reconciliation, matched exit conditions and actual stop quantities;
the full attention count remains visible beyond the five-row preview. Row details display exact source entry windows,
exit guidance and evidence. Unavailable data is distinct from a verified empty
cohort. Error or expired-response states hide old research rows. Research is not
real-account advice. Guidance remains explicitly `NOT_ASSESSED`.

Theme follows `prefers-color-scheme`, without a manual theme setting. Language
switches between English and Chinese; analysis keeps its original language.
Only language preference is stored in localStorage. API data remains in memory,
with no persisted query cache. Polling pauses in background tabs and stops
after a 401/403; previously loaded views are cleared on loss of access.

## Development boundaries

- `src/app`: providers, router, shared styles.
- `src/pages`: compose feature sections.
- `src/features`: feature queries and views.
- `src/shared/api`: fetch client, generated OpenAPI/types; not business logic.
- `src/shared/ui`: shadcn primitives and shared display states.
- `src/shared/i18n`: English/Chinese interface copy.

`npm run build` type-checks and builds; `npm test` checks request handling and
rendering semantics. Run `make ui-contract` from the repository root after any
Python contract change. Do not edit generated `schema.d.ts` manually. The
frontend can build without Python, PostgreSQL or provider credentials.

Saved reports preserve their original text, evidence cutoff and generation time.
Report history uses bounded server cursors; report links retain the exact saved
record ID. Strategy, funnel and system observations reuse read-only backend
projections. Production authentication and static Web delivery are implemented;
see `../deploy/ui/README.md` for the separate deployment configuration. Local
development still uses an explicit loopback-only identity.
