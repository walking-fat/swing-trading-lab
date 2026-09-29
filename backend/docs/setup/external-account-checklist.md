# External Account Setup Checklist

Do not paste secrets into chat, source control, screenshots, issue trackers, or
browser-side configuration. Store secrets only in a password manager and the
approved ignored mode-600 environment file for each authority domain.

## 1.x account boundary

Version 1.x uses only:

- Alpaca Paper for autonomous Paper execution;
- Massive Stocks for market bars, reference data, and discovery;
- Alpha Vantage for common-stock earnings-calendar evidence;
- OpenAI for daily analysis and structured strategy hypotheses;
- AWS Lightsail for the autonomous runtime;
- Gmail SMTP for owner notifications;
- healthchecks.io for the external dead-man heartbeat.

Robinhood follows `docs/owner-decisions.md` and the handoff board: the main account
gets read-only monitoring only (T10, on hold; order tools blocked in code), and a
separate Agentic account only after the T11 gates. Do not connect either until the
owner starts that task.

## Provider setup

### Massive and Alpha Vantage

- Create a Massive Stocks API key and store it as `MASSIVE_API_KEY`.
- Create an Alpha Vantage key and store it as `ALPHA_VANTAGE_API_KEY`.
- Do not purchase TMX Corporate Events for this project: ADR 0024 defines the
  Alpha Vantage replacement.
- Use the repository's hidden-input configuration scripts; never place keys in
  argv or logs.

References: [Massive REST Quickstart](https://massive.com/docs/rest/quickstart),
[Alpha Vantage documentation](https://www.alphavantage.co/documentation/).

### Alpaca Paper

- Generate credentials in the Paper environment only.
- Confirm the endpoint is `https://paper-api.alpaca.markets`.
- Store the key and secret as `ALPACA_PAPER_API_KEY` and
  `ALPACA_PAPER_API_SECRET`.
- Never reuse Live brokerage credentials.

Reference: [Alpaca authentication](https://docs.alpaca.markets/us/v1.1/docs/authentication-1).

### OpenAI

- Use a project-scoped API key stored as `OPENAI_API_KEY`.
- API billing is separate from ChatGPT and Codex subscriptions.
- Configure billing notifications and review usage independently.
- Never expose the key through browser/public environment variables.

References: [OpenAI API quickstart](https://developers.openai.com/api/docs/quickstart),
[billing](https://platform.openai.com/settings/organization/billing/overview),
and [usage limits](https://platform.openai.com/settings/organization/limits).

### AWS and Gmail

- Keep one MFA-protected AWS account for 1.x and avoid routine root-account use.
- The Lightsail instance, static IP, restricted firewall, automatic snapshots,
  validated database backup, host watchdog, and `StatusCheckFailed` alarm must
  remain enabled.
- Keep PostgreSQL and the review API bound to loopback, not the public internet.
- Store the Gmail app password only in the notifier's mode-600 environment file.

### healthchecks.io (dead-man heartbeat)

- One check, period 1 h, grace 2 h, alerting the owner by email.
- Store its ping URL as `DEADMAN_PING_URL` in the notifier's `.env.notification`;
  the host health alert pings it hourly.

See [cloud operations](cloud-operations.md) for the current runtime and recovery rules.

## Credential receipt record

This table records status only, never secret values.

| Provider | 1.x status | Verified |
| --- | --- | --- |
| Massive Stocks | Configured and provider-verified | 2026-09-04 |
| Alpha Vantage | Configured and provider-verified | 2026-09-04 |
| Alpaca Paper | Configured and provider-verified | 2026-09-04 |
| OpenAI API | Configured and advisor-verified | 2026-09-04 |
| AWS Lightsail | Deployed with health, backup, and alarm controls | 2026-09-04 |
| Gmail SMTP | Configured and owner receipt verified | 2026-09-04 |
| healthchecks.io | Dead-man heartbeat configured, first ping sent | 2026-09-28 |
