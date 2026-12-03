# notify-proxy

A small self-hosted webhook router that turns [Coolify](https://coolify.io) (and generic) webhook events into **Telegram**, **[ntfy](https://ntfy.sh)**, **[Mattermost](https://mattermost.com)**, **Slack**, **Discord** and **Email** notifications — with a web admin UI for managing bots, projects and per-destination routing.

Point Coolify's notification webhook at one URL, then fan events out to whichever chats/topics you want, with per-project and per-destination filtering (all events / errors only / off).

## Features

- **Central Coolify router** — one incoming webhook, routed to the right project by `application_uuid`, app name, or `server_uuid`, with a configurable default catch-all.
- **Per-project direct webhooks** — each project also gets its own tokenized URL for non-Coolify sources.
- **Multiple notifiers** — Telegram, ntfy, Mattermost (REST API v4; DMs/channels), Slack & Discord (incoming webhooks), and Email (SMTP); credentials are stored once per *bot* and reused across destinations.
- **Filtering** — `all`, `errors_only`, or `off`, configurable per project and overridable per destination.
- **Telegram chat-ID verification** — resolve `@usernames` to chat IDs and verify private chats via a dedicated verification bot.
- **Admin UI** — HTTP Basic Auth, or **OAuth login** (GitHub / Microsoft365) with admin approval and per-resource ownership; sync projects directly from the Coolify API.

## Quick start

Requires Docker. Build the image and run it locally:

```bash
cp .env.example .env
# edit .env — ADMIN_PASSWORD is REQUIRED (the app refuses to start without it)
docker build -t notify-proxy:local .     # or: make build
docker run --rm --env-file .env -p 127.0.0.1:8000:8000 -v notify-proxy-data:/data notify-proxy:local
```

Open <http://localhost:8000/admin> and log in as `ADMIN_USER` / `ADMIN_PASSWORD`. Data is persisted in the `/data` volume (SQLite). In production, put the admin UI behind your own reverse proxy / TLS.

### Prebuilt image

Every push to `main` publishes the image to the GitHub Container Registry as `ghcr.io/muhkuh2005/notify-proxy:main` and `ghcr.io/muhkuh2005/notify-proxy:<commit-sha>` (linux/amd64). Each image carries two signed attestations: SLSA build provenance and a CycloneDX SBOM. Verify both with the GitHub CLI before you run an image:

```bash
gh attestation verify oci://ghcr.io/muhkuh2005/notify-proxy:main --repo muhkuh2005/notify-proxy
gh attestation verify oci://ghcr.io/muhkuh2005/notify-proxy:main --repo muhkuh2005/notify-proxy \
  --predicate-type https://cyclonedx.org/bom
```

The SBOM is also attached to each workflow run as an artifact.

`docker-compose.yaml` is the production deployment for Coolify: it pulls a prebuilt image (`NOTIFY_PROXY_IMAGE`), joins the external `coolify` network and publishes no host port. It does not work on a plain Docker host without changes.

The container runs hardened: as the unprivileged user `10001:10001`, with a read-only root filesystem (only `/data` and a `/tmp` tmpfs are writable), all capabilities dropped, `no-new-privileges` and a 256 MiB memory limit. uvicorn runs without an access log, because it would record the webhook token from the URL path.

> **Upgrading an existing deployment:** images before this change ran as root, so the files in the `data` volume belong to root. Hand them to the new user once before the first start, e.g. `docker run --rm -v <volume>:/data alpine chown -R 10001:10001 /data`.

> The app **refuses to boot** if `ADMIN_PASSWORD` is unset or still `changeme`. Set a strong one.

## Configuration

All configuration is via environment variables:

| Variable | Required | Default | Purpose |
|---|---|---|---|
| `ADMIN_USER` | no | `admin` | Admin UI username (HTTP Basic) |
| `ADMIN_PASSWORD` | **yes** | — | Admin UI password; app won't start if unset/`changeme` |
| `DATABASE_URL` | no | `sqlite:////data/notify-proxy.db` | SQLAlchemy database URL |
| `TOKEN_ENCRYPTION_KEY` | no | — | Fernet key; encrypts secret columns (tokens, webhook URLs, SMTP pw) at rest |
| `RATELIMIT_ENABLED` | no | `true` | In-memory per-IP rate limiting on login + webhooks |
| `RATELIMIT_LOGIN_PER_MIN` | no | `10` | Requests per minute and IP on `/login` and `/auth/*` |
| `RATELIMIT_WEBHOOK_PER_MIN` | no | `120` | Requests per minute and IP on `/webhook/*` |
| `NOTIFY_RETRY_ATTEMPTS` | no | `3` | Send attempts per notification (exponential backoff) |
| `LOG_LEVEL` | no | `INFO` | `DEBUG` / `INFO` / `WARNING`. `docker-compose.yaml` pins `INFO`: at `DEBUG` the app logs whole payloads |
| `COOLIFY_BASE_URL` | no | — | Coolify instance URL, enables "Sync from Coolify" |
| `COOLIFY_TOKEN` | no | — | Coolify API token (for sync) |
| `COOLIFY_INCOMING_TOKEN` | no | — | Shared token Coolify must include in the webhook URL |
| `VERIFICATION_BOT_TOKEN` | no | — | Telegram bot used for chat-ID verification (also settable in the Settings UI) |
| `NOTIFY_PROXY_IMAGE` | no | `ghcr.io/your-org/notify-proxy:main` | Image reference used by `docker-compose.yaml` |
| `OAUTH_ENABLED_PROVIDERS` | no | — | Comma list of `github,microsoft`. When set, OAuth replaces Basic Auth |
| `SESSION_SECRET` | with OAuth | — | Long random string signing the session cookie (required in OAuth mode) |
| `BASE_URL` | with OAuth | — | Public URL; OAuth redirect = `{BASE_URL}/auth/{provider}/callback` |
| `OAUTH_ADMIN_EMAILS` | no | — | Emails auto-promoted to admin; if empty, the **first** login becomes admin |
| `GITHUB_CLIENT_ID` / `GITHUB_CLIENT_SECRET` | for GitHub | — | GitHub OAuth app credentials |
| `MICROSOFT_CLIENT_ID` / `MICROSOFT_CLIENT_SECRET` | for MS | — | Entra/Azure AD app credentials |
| `MICROSOFT_TENANT` | no | `common` | Tenant id, or `common` / `organizations` |

## Authentication

Two modes, selected automatically:

- **Basic Auth** (default): single admin via `ADMIN_USER` / `ADMIN_PASSWORD`.
- **OAuth** (when `OAUTH_ENABLED_PROVIDERS` is set): users sign in with GitHub or
  Microsoft365. **A successful login does not grant access** — new users land in a
  *pending* state until an admin approves them. Admins can approve/block/promote
  users under **Users**.

  Bootstrapping the first admin: any email in `OAUTH_ADMIN_EMAILS` becomes
  admin+approved on login. If that list is empty, the **first** user to log in
  becomes admin — so with public providers (e.g. GitHub), **always set
  `OAUTH_ADMIN_EMAILS`** to avoid a stranger claiming admin first.

  Each OAuth user owns the bots/destinations they create (`private` by default).
  Marking a resource `global` lets other approved users *use* it (and, for bots,
  send through its token); editing stays with the owner. Admins can do everything.

  Register the OAuth app's redirect URI as `{BASE_URL}/auth/<provider>/callback`.

## Endpoints

| Method | Path | Description |
|---|---|---|
| `GET` | `/health` | Health check (`{"status":"ok"}`) |
| `POST` | `/webhook/coolify/{token}` | Central Coolify router; `token` must equal `COOLIFY_INCOMING_TOKEN` |
| `POST` | `/webhook/{token}` | Per-project direct webhook (token shown in the project's admin page) |
| `GET` | `/admin` | Admin UI (HTTP Basic Auth, or OAuth login when enabled) |

### Wiring up Coolify

In Coolify → **Team Settings → Notifications → Webhook**, set the URL to:

```
https://<your-host>/webhook/coolify/<COOLIFY_INCOMING_TOKEN>
```

Then open the admin UI, **Sync from Coolify**, and attach Telegram/ntfy destinations to each project.

## Tech stack

FastAPI · SQLAlchemy 2 · SQLite · Jinja2 · httpx. Runs as a single container (`uvicorn`).

## Development

Requires Python 3.12+ and `make`. See [CONTRIBUTING.md](CONTRIBUTING.md) for details.

```bash
make install   # creates .venv, installs runtime + dev dependencies
make dev       # http://127.0.0.1:8000/admin — user "admin", password "dev"
make test      # tests + coverage gate, as in CI
make lint      # ruff, as in CI
```

## Security notes

- **Set `COOLIFY_INCOMING_TOKEN`.** The `/webhook/coolify/{token}` endpoint is only enabled when this token is configured; requests must include it. Leave it unset and the endpoint stays disabled (returns 404).
- **Set `TOKEN_ENCRYPTION_KEY`.** Without it, bot tokens, webhook URLs and SMTP passwords are stored as plaintext in the SQLite database. Either way, protect the `/data` volume and keep the database off shared storage.
- **Put the admin UI behind TLS** (reverse proxy). HTTP Basic Auth sends credentials in every request.

## License

[MIT](LICENSE) © 2026 Pascal Borkenhagen
