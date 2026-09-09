# Owner-only Lightsail preview

The React build and FastAPI read API run together on Lightsail. Your computer
only runs an SSH tunnel and a browser. No domain, Cloudflare account or Tailscale
client is needed. SSH authenticates access using your existing private key;
the application accepts only loopback Host names and the exact local alias
`swingnotes` to guard against DNS rebinding.

## Daily use

From the repository root on your Mac:

```sh
bash deploy/ui/ssh-preview.sh start
```

Open **http://127.0.0.1:5175**. The local address forwards to the server; it reads
the cloud database, not the local development database. The tunnel runs in the
background. After a network change, restart it if needed. No local Docker, Python
or Vite process is required for this address.

```sh
bash deploy/ui/ssh-preview.sh status
bash deploy/ui/ssh-preview.sh stop
```

`SWING_SSH_KEY` optionally overrides the default private-key path. SSH uses strict
host-key checking and fails if the local port is occupied. The separate 5173
development preview remains independent.

### Optional friendly name

To use **http://swingnotes:5175**, add this one-time mapping on your Mac:

```sh
printf '\n127.0.0.1 swingnotes\n' | sudo tee -a /etc/hosts >/dev/null
```

This requires your Mac administrator password and affects only this computer.
It does not register a public domain. Keep the SSH tunnel running as usual.
Port 5175 avoids needing administrator privileges each time the tunnel starts;
an HTTP URL without a port would require a listener on port 80.

## Deployment boundary

`compose.ui-ssh.yaml` runs as project `swing-notes-ssh`, outside the Paper stack.
Only host `127.0.0.1:8081` is published. Do not change it to `0.0.0.0` or route a
public proxy to this mode: it relies on the SSH transport, not a web login.
Trusted administrators of the Lightsail host can also reach its loopback port.
Docker must be version 28+ for the intended published-loopback isolation.

The container has a 256 MiB memory limit, half-CPU limit, read-only filesystem,
bounded logs and no provider/broker/OpenAI/SMTP credentials. The sole database
login is `swing_ui_reader`, with explicit SELECT grants from `reader-grants.sql`,
read-only transactions by default and a five-second statement timeout. Create
its password on the host; keep `database.env` private and out of release archives.

Private deployment directory: `/opt/swing-notes-ssh`. Its `compose.env` records
only `UI_IMAGE` and the private `UI_DATABASE_ENV_FILE` path. The immutable image
is built locally for `linux/amd64`, inspected and transferred over SSH. Deploy:

```sh
docker compose -p swing-notes-ssh --env-file /opt/swing-notes-ssh/compose.env \
  -f /opt/swing-notes-ssh/compose.ui-ssh.yaml up -d --no-build
```

No migration or Paper service command belongs in this deployment. Production
already uses schema `0030_position_marks`; do not repeat the earlier migration.

## Acceptance and rollback

Before starting the UI, run `scripts/check_ui_read_models.py` in the release image
with the reader credentials and verify its lack of write/DDL privileges. After
startup verify session identity `ssh`, HTML/assets/deep links, all data endpoints,
no-store headers, rejection of other Host names and write methods, and denial of
the public-IP 8081 port. Compare the seven business container IDs/start times
before and after to confirm this release has not restarted them.

Inspect the real cloud UI in Chrome, including report detail and fresh account
timestamps. A stale report, an empty holding set or zero orders is not itself a
failed service. The UI displays persisted observations, not streaming quotes.

To remove the preview, stop the Mac tunnel and run `down` for project
`swing-notes-ssh` only. Retain the previous verified UI image for rollback. The
business database, worker, planner, advisor, governor and notifier remain intact.
