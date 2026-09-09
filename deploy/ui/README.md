# Optional Cloudflare deployment

The current owner-approved path is [SSH-only access](SSH-README.md). Domain
purchase and Cloudflare deployment are deferred; the following is the optional
future browser-login configuration.

The UI runs as a separate Compose project on the existing Lightsail host. It does
not start, stop, migrate, arm or configure Paper workers. It serves the React build
and `/api/v1` from one FastAPI origin; every HTML, asset and API request passes the
same identity check. No host ports are published. Tunnel has no database network.

## Preparation

Confirmed Cloudflare team: `example-team`, Zero Trust Free. Final hostname and
approved reader emails remain owner decisions. This release has not been deployed.

1. Verify the account email and enable account MFA. Choose/register the domain.
2. Create a self-hosted Access application covering the **entire hostname**, with
   no path exceptions. Use email OTP, an explicit email allow policy (maximum five
   readers) and a 24-hour session. Do not add Bypass or Everyone policies.
3. Record the application's audience tag. Configure a remotely managed Tunnel with
   one public hostname pointing to `http://ui-web:8080`. Preserve the public Host
   header (or set its HTTP Host Header override to that hostname). Enable Access
   JWT validation at Tunnel as an additional check. Do not publish DB, operational
   API or Vite routes. DNS alone is not an access policy.
4. Save the Tunnel token in a private host file. Pin a reviewed cloudflared image
   version/digest supporting `--token-file` (2025.4.0 or newer). The token is mounted
   as a file, not included in command arguments or source control.

## Host configuration

Use private files outside the repository/release tree. The policy directory must
be readable by the container's `app` user; mount the directory so atomic file
replacement is visible without recreating the container.

Copy `access.example.json` to that directory as `access.json` and set the approved
emails. All readers see the same Paper account. The file is re-read each request;
missing, malformed or oversized policies fail closed. Do not use example emails
as a real access policy.

Provision a dedicated PostgreSQL login `swing_ui_reader` with `NOSUPERUSER`,
`NOCREATEDB`, `NOCREATEROLE`, `NOREPLICATION`, `CONNECT` on `swing`, `USAGE` on
`public`, and `SELECT` on the tables used by these read models. Set
`default_transaction_read_only=on` and `statement_timeout='5s'`. Do not grant
membership in `swing` or write/DDL privileges. Store its password directly in the
private credential file using the normal host secret procedure. The credential
file contains only `DATABASE_URL=postgresql+psycopg://swing_ui_reader:…@postgres:5432/swing`.

A private Compose environment file supplies these non-secret values/paths:

```dotenv
UI_ACCESS_ISSUER=https://example-team.cloudflareaccess.com
UI_ACCESS_AUDIENCE=replace-with-application-audience
UI_PUBLIC_HOST=replace-with-final-hostname
UI_DATABASE_ENV_FILE=/etc/swing-notes/database.env
UI_ACCESS_POLICY_DIR=/etc/swing-notes/policy
UI_TUNNEL_TOKEN_FILE=/etc/swing-notes/tunnel-token
UI_TUNNEL_IMAGE=replace-with-reviewed-cloudflare/cloudflared-image
```

After the owner approves the concrete release and external configuration:

```sh
docker compose -p swing-notes --env-file /etc/swing-notes/compose.env -f compose.ui-private.yaml up --build -d
```

The UI can read older position snapshots with unknown prices. Migration
`0030_position_marks` enables newly collected broker marks and must be coordinated
with the Paper runtime release and its exact-head readiness check. Never run a
migration merely to preview the UI. Do not deploy an old worker binary against a
new readiness head or silently restart the existing Paper stack.

### Data compatibility preflight

The earlier UI check verified compatibility with schema 0029. The accepted
backend release has since upgraded production to `0030_position_marks`
(runtime `670b2f4`). Do not schedule that migration again. UI deployment remains
independent of the already accepted backend release.

The reusable checker below runs from the backend directory with `DATABASE_URL`
supplied securely. Each connection defaults to read-only transactions and a
five-second statement timeout. Output contains bounded status/count/timestamp
metadata, not report prose, account balances or credentials. A nonzero exit means
at least one read model was unavailable or failed; it does not by itself mean the
worker is unhealthy. Re-run it with the dedicated reader account before launch
to verify its grants as well as the data.

```sh
PYTHONPATH=src python scripts/check_ui_read_models.py
```

The checked host is x86-64 with 2 GiB RAM. Prepare a `linux/amd64` UI image locally
and transfer it over SSH for the release, so frontend/package builds do not
compete with the running Paper services. Start the UI/Tunnel as the separate
project only after the domain, reader identity and Access policy are configured.

## Verification and revocation

Before accepting publication, verify allowed OTP login, denied email, session
expiry, forged email-only headers, wrong-host access, and direct-origin denial.
Check that `/`, a deep link, assets and `/api/v1/session` are all protected, and
that `/review/*`, `/advisor/*`, docs and unknown API paths are not exposed. Confirm
`private, no-store` on responses and no CDN cache rules override it.

Remove a reader from **both** Access and `access.json`, then revoke their Access
session. Optionally add the authenticated subject to `revoked_subjects`, or set
`not_before` to a UTC ISO timestamp to revoke all earlier-issued tokens. Local
policy removal rejects the next request even if an otherwise-valid JWT is cached.
Cloudflare session revocation is enforced at the edge; offline signature checking
alone cannot observe edge revocation. Verify a previously open tab receives
401/403, clears its account data and stops polling. Never paste a JWT into chat or
a third-party token decoder.

Stop only the `swing-notes` project to roll back the UI/Tunnel. Paper and notifier
continue independently. Keep the forward schema and deploy only a compatible
backend runtime; do not delete historical observations or reports. Notification
routing is unchanged by this deployment.

References: [JWT validation](https://developers.cloudflare.com/cloudflare-one/access-controls/applications/http-apps/authorization-cookie/validating-json/),
[session management](https://developers.cloudflare.com/cloudflare-one/access-controls/access-settings/session-management/),
[Tunnel parameters](https://developers.cloudflare.com/tunnel/advanced/run-parameters/).
