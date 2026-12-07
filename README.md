# notify-proxy

A small self-hosted webhook router that turns [Coolify](https://coolify.io) (and generic) webhook events into **Telegram**, **[ntfy](https://ntfy.sh)**, **[Mattermost](https://mattermost.com)**, **Slack**, **Discord** and **Email** notifications — with a web admin UI for managing bots, projects and per-destination routing.

Point Coolify's notification webhook at one URL, then fan events out to whichever chats/topics you want, with per-project and per-destination filtering (all events / errors only / off).

## Features

- **Central Coolify router** — one incoming webhook, routed to the right project by `application_uuid`, app name, or `server_uuid`, with a configurable default catch-all.
- **Per-project direct webhooks** — each project also gets its own tokenized URL for non-Coolify sources.
- **Multiple notifiers** — Telegram, ntfy, Mattermost (REST API v4; DMs/channels), Slack & Discord (incoming webhooks), and Email (SMTP); credentials are stored once per *bot* and reused across destinations.
- **Filtering** — `all`, `errors_only`, or `off`, configurable per project and overridable per destination.
- **Telegram chat-ID verification** — resolve `@usernames` to chat IDs and verify private chats via a dedicated verification bot.
- **Admin UI** — HTTP Basic Auth, or **OAuth/OIDC login** (GitHub, Microsoft365, Google, GitLab incl. self-hosted, any OIDC provider such as Authentik) or login via an authenticating reverse proxy (Authentik outpost) with admin approval and per-resource ownership; sync projects directly from the Coolify API.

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

Every push to `main` that passes lint and tests publishes the image to the GitHub Container Registry as `ghcr.io/muhkuh2005/notify-proxy:main` and `ghcr.io/muhkuh2005/notify-proxy:<commit-sha>` (linux/amd64). Each image carries two signed attestations: SLSA build provenance and a CycloneDX SBOM. Verify both with the GitHub CLI before you run an image:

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
| `RATELIMIT_ENABLED` | no | `true` | In-memory [rate limiting](#rate-limiting) per client address on login, webhooks and failed Basic logins |
| `RATELIMIT_LOGIN_PER_MIN` | no | `10` | Requests per minute and client on `/login` and `/auth/*`; also failed Basic logins per minute and client |
| `RATELIMIT_WEBHOOK_PER_MIN` | no | `120` | Requests per minute and client on `/webhook/*` |
| `TRUSTED_PROXIES` | no | loopback + private ranges | Comma list of reverse-proxy addresses/networks whose `X-Forwarded-For` names the client, or `none`; see [Rate limiting](#rate-limiting) |
| `NOTIFY_RETRY_ATTEMPTS` | no | `3` | Send attempts per notification (exponential backoff) |
| `LOG_LEVEL` | no | `INFO` | `DEBUG` / `INFO` / `WARNING` |
| `COOLIFY_BASE_URL` | no | — | Coolify instance URL, enables "Sync from Coolify" |
| `COOLIFY_TOKEN` | no | — | Coolify API token (for sync) |
| `COOLIFY_INCOMING_TOKEN` | no | — | Shared token Coolify must include in the webhook URL |
| `VERIFICATION_BOT_TOKEN` | no | — | Telegram bot used for chat-ID verification (also settable in the Settings UI) |
| `NOTIFY_PROXY_IMAGE` | no | `ghcr.io/your-org/notify-proxy:main` | Image reference used by `docker-compose.yaml` |
| `OAUTH_ENABLED_PROVIDERS` | no | — | Comma list of `github`, `microsoft`, `google`, `gitlab` and names of generic OIDC providers. When set, OAuth replaces Basic Auth |
| `SESSION_SECRET` | with OAuth | — | Long random string signing the session cookie (required in OAuth mode) |
| `BASE_URL` | with OAuth; recommended behind a proxy that rewrites `Host` | — | Public URL; OAuth redirect = `{BASE_URL}/auth/{provider}/callback`; also an accepted `Origin` for [cross-site checks](#cross-site-requests) |
| `OAUTH_ADMIN_EMAILS` | no | — | Emails auto-promoted to admin; if empty, the **first** login becomes admin |
| `GITHUB_CLIENT_ID` / `GITHUB_CLIENT_SECRET` | for GitHub | — | GitHub OAuth app credentials |
| `MICROSOFT_CLIENT_ID` / `MICROSOFT_CLIENT_SECRET` | for MS | — | Entra/Azure AD app credentials |
| `MICROSOFT_TENANT` | no | `common` | Tenant id, or `common` / `organizations` |
| `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET` | for Google | — | Google OAuth client credentials |
| `GITLAB_CLIENT_ID` / `GITLAB_CLIENT_SECRET` | for GitLab | — | GitLab application credentials (scopes `openid email profile`) |
| `GITLAB_BASE_URL` | no | `https://gitlab.com` | Root URL of a self-hosted GitLab (a sub-path such as `/gitlab` is allowed) |
| `OIDC_<NAME>_DISCOVERY_URL` | for generic OIDC | — | Discovery URL of provider `<name>` (`…/.well-known/openid-configuration`) |
| `OIDC_<NAME>_CLIENT_ID` / `OIDC_<NAME>_CLIENT_SECRET` | for generic OIDC | — | Client credentials of provider `<name>` |
| `OIDC_<NAME>_LABEL` | no | name | Button text on the login page |
| `OIDC_<NAME>_SCOPE` | no | `openid email profile` | Requested scopes |
| `OIDC_<NAME>_TRUST_EMAIL` | no | `false` | Treat the `email` claim as verified even without `email_verified: true` |
| `PROXY_AUTH_ENABLED` | no | `false` | Log users in from the headers of an authenticating reverse proxy |
| `PROXY_AUTH_TRUSTED_PROXIES` | with proxy login | — | Comma list of proxy addresses/networks; headers from anyone else are ignored |
| `PROXY_AUTH_UID_HEADER` | no | `X-authentik-uid` | Header with the stable user id |
| `PROXY_AUTH_EMAIL_HEADER` | no | `X-authentik-email` | Header with the email |
| `PROXY_AUTH_NAME_HEADER` | no | `X-authentik-name` | Header with the display name |
| `PROXY_AUTH_TRUST_EMAIL` | no | `false` | Treat the header email as verified (for `OAUTH_ADMIN_EMAILS`) |
| `PROXY_AUTH_LOGOUT_URL` | no | — | Where `/logout` sends the user, e.g. `/outpost.goauthentik.io/sign_out` |

## Authentication

Selected automatically:

- **Basic Auth** (default): single admin via `ADMIN_USER` / `ADMIN_PASSWORD`.
- **OAuth/OIDC** (when `OAUTH_ENABLED_PROVIDERS` is set): users sign in with GitHub,
  Microsoft365, Google, GitLab or a generic OIDC provider. **A successful login does not grant access** — new users land in a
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

  The admin-email bootstrap only counts emails the provider marks as verified
  (`email_verified: true`). If your IdP does not send that claim, either set
  `OIDC_<NAME>_TRUST_EMAIL=true` for that provider or leave `OAUTH_ADMIN_EMAILS`
  empty and log in first.

- **Proxy login** (when `PROXY_AUTH_ENABLED=true`): an authenticating reverse proxy
  logs the user in and passes identity headers. Users go through the same
  *pending* / approval flow (stored with provider `proxy`). Combines with OAuth.

### GitLab (self-hosted)

Create an application under **Admin → Applications** (or a group/user application)
with redirect URI `{BASE_URL}/auth/gitlab/callback`, the scopes `openid email profile`
and *Confidential* on. Then set:

```
OAUTH_ENABLED_PROVIDERS=gitlab
GITLAB_BASE_URL=https://git.example.com
GITLAB_CLIENT_ID=…
GITLAB_CLIENT_SECRET=…
```

### Generic OIDC (e.g. Authentik, Keycloak)

Pick a provider name, list it in `OAUTH_ENABLED_PROVIDERS` and set `OIDC_<NAME>_*`.
For Authentik create an *OAuth2/OpenID Provider* (confidential client, redirect URI
`{BASE_URL}/auth/authentik/callback`) and an application for it:

```
OAUTH_ENABLED_PROVIDERS=authentik
OIDC_AUTHENTIK_DISCOVERY_URL=https://auth.example.com/application/o/<app-slug>/.well-known/openid-configuration
OIDC_AUTHENTIK_CLIENT_ID=…
OIDC_AUTHENTIK_CLIENT_SECRET=…
OIDC_AUTHENTIK_LABEL=Company SSO
```

The app uses PKCE (S256) and refuses to log in if the provider's `issuer` does not
belong to the discovery URL. In Authentik keep the provider's *Issuer mode* at
"Each provider has a different issuer" (the default); the shared-issuer mode fails
this check.

### Authentik as an authenticating proxy (forward auth)

Here Authentik authenticates every request before it reaches notify-proxy, either
as a *Proxy Provider* outpost in front of the app or via Traefik `forwardAuth`.
notify-proxy reads `X-authentik-uid`, `X-authentik-email` and `X-authentik-name`.

```
PROXY_AUTH_ENABLED=true
PROXY_AUTH_TRUSTED_PROXIES=10.0.1.5    # exactly the proxy's address as the app sees it
PROXY_AUTH_LOGOUT_URL=/outpost.goauthentik.io/sign_out
```

Security requirements (operator responsibility):

- **Anyone who can reach the app directly can send these headers.** Only the
  addresses in `PROXY_AUTH_TRUSTED_PROXIES` are believed, so list exactly the
  proxy (Traefik or the outpost), not a whole Docker range, and do not publish
  the app port elsewhere.
- IP trust is weak on shared Docker networks. The bundled `docker-compose.yaml`
  joins the external `coolify` network, so every container on that network can
  reach the app. Trust a range there only if you trust all of those containers,
  and give the proxy a fixed address.
- The proxy must overwrite or strip client-supplied `X-authentik-*` headers on
  every route that reaches the app. Check this for your setup (for Traefik:
  `authResponseHeaders` of the `forwardAuth` middleware). On a route excluded
  from forward auth, client headers reach the app unchanged from a trusted
  address. Exclude only `/webhook/*` and `/health`: they do not read the headers.
- Proxy login checks the TCP peer address, never `X-Forwarded-For`: the image runs
  uvicorn with `--no-proxy-headers`, so `FORWARDED_ALLOW_IPS` has no effect.
  `X-Forwarded-For` only decides the client address for rate limiting, and only
  from `TRUSTED_PROXIES` (see [Rate limiting](#rate-limiting)). That list does
  not grant login rights; in a forward-auth setup both name the same proxy.
- Coolify cannot log in, so `/webhook/*` and `/health` must bypass forward auth.
- Authentik users can change their own email, so the header email is unverified
  unless you set `PROXY_AUTH_TRUST_EMAIL=true`.
- Cross-site protection applies to proxy login as to every other mode (see
  [Cross-site requests](#cross-site-requests)).

Proxy-only mode needs neither `SESSION_SECRET` nor `ADMIN_PASSWORD`.

### Cross-site requests

Browsers send Basic credentials and the proxy's login cookie with requests that
another site triggers, and the OAuth session cookie (`SameSite=Lax`) with
requests from sibling subdomains. In every auth mode, a state-changing request
(`POST` and any other method but `GET`, `HEAD`, `OPTIONS`) to the admin UI is
therefore rejected with 403 when its `Sec-Fetch-Site` is not `same-origin` or
`none`, or, without that header, when its `Origin` matches neither the `Host`
header nor `BASE_URL`. Requests without either header (scripts, `curl`) are not
browsers and pass. `/webhook/*` and `/health` are not checked. GET requests are
not checked either, including `/logout` and starting a destination verification.
Each rejection is logged as a warning with the `Sec-Fetch-Site`, `Origin` and
`Host` values.

Browsers send `Sec-Fetch-Site` only to HTTPS (and localhost) origins. Over plain
HTTP the `Origin` check decides, so behind a reverse proxy either forward the
original `Host` header (Traefik and Caddy do by default) or set `BASE_URL` to
the public URL. A `Referrer-Policy: no-referrer` header makes browsers send
`Origin: null` on plain HTTP, which is rejected.

## Rate limiting

In-memory, per process, lost on restart (several replicas would each allow the
full limit). All limits use a sliding 60-second window per client address:

| What | Limit | Setting |
|---|---|---|
| Requests to `/login` and `/auth/*` (one bucket) | 10 per minute | `RATELIMIT_LOGIN_PER_MIN` |
| Requests to `/webhook/*` | 120 per minute | `RATELIMIT_WEBHOOK_PER_MIN` |
| Failed HTTP Basic logins (wrong user or password) on the admin UI | 10 per minute | `RATELIMIT_LOGIN_PER_MIN` |

Over the limit the app answers `429 {"detail": "rate limit exceeded"}`. For
Basic auth this happens before the password is checked, so a correct password
from a limited client is refused too, until its failures are older than a
minute. Requests without credentials and successful logins are never counted,
so a logged-in admin is never throttled. `RATELIMIT_ENABLED=false` switches all
of it off.

**No account lockout.** The limit belongs to the client address (IPv6: its
`/64`), never to the user name: an attacker can only use up their own
address's attempts, and the admin can still log in from anywhere else. Clients
behind one address (NAT, or every client when `TRUSTED_PROXIES` is wrong for
the deployment) share it.

**Client address.** The TCP peer, unless the peer is in `TRUSTED_PROXIES` and
sends `X-Forwarded-For`; then the right-most entry that is not itself a trusted
proxy. Every entry must be an IP address; otherwise the peer address is used.
The default trusts loopback and the private ranges
(`127.0.0.0/8,::1/128,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,fc00::/7`), which
fits a reverse proxy on a Docker network with no setting. Its limit: any peer
with a private address (another container on a shared Docker network, a LAN
host when the port is published) can still choose its address. To close that,
set the proxy's exact address or subnet, e.g. for the Coolify network
`docker network inspect coolify --format '{{(index .IPAM.Config 0).Subnet}}'`.
Behind a proxy with a public address, list that address. `none` trusts no one.
The proxy must replace a client-sent `X-Forwarded-For` or append to it (Traefik
replaces it by default). An invalid entry stops the app at boot. Headers from a
peer outside the list are ignored, with one warning per process
(`Ignoring X-Forwarded-For from <peer>: not in TRUSTED_PROXIES`); if it names
your proxy, add the proxy to `TRUSTED_PROXIES`.

## Endpoints

| Method | Path | Description |
|---|---|---|
| `GET` | `/health` | Health check: queries the `projects` table and, for a SQLite file (over its own connection), takes the write lock and rolls back without changing data; `200 {"status":"ok"}`, also while another writer holds the lock, or `503 {"status":"error"}` when the database cannot be opened, read or written, e.g. a read-only file (error class and SQLite error name in the server log) |
| `POST` | `/webhook/coolify/{token}` | Central Coolify router; `token` must equal `COOLIFY_INCOMING_TOKEN`, otherwise `404`. Answers as soon as the project is resolved and sends the notifications in the background: `200 {"routed": true, "project": "<name>", "queued": true}`; `200 {"routed": false, "reason": "..."}` for an empty Coolify ping or when no project matches and no default is set |
| `POST` | `/webhook/{token}` | Per-project direct webhook (token shown in the project's admin page); unknown token `404`. Sends the notifications in the background and answers `200 {"project": "<name>", "queued": true}` |
| `GET` | `/admin` | Admin UI (HTTP Basic Auth, or OAuth/proxy login when enabled) |

`"queued": true` means accepted, not delivered. The webhook response carries no per-destination results; failed or dropped sends are logged on the server. Notifications still queued when the process stops are lost.

### Wiring up Coolify

In Coolify → **Team Settings → Notifications → Webhook**, set the URL to:

```
https://<your-host>/webhook/coolify/<COOLIFY_INCOMING_TOKEN>
```

Then open the admin UI, **Sync from Coolify**, and attach Telegram/ntfy destinations to each project.

## Deployment

The production setup (Coolify application, pipeline secrets and variables, deploy flow, rollback to a commit image, token rotation, backup) is documented in [docs/deployment.md](docs/deployment.md).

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
- **Check `TRUSTED_PROXIES`** when the app is behind a reverse proxy with a public address or shares a Docker network with untrusted containers; see [Rate limiting](#rate-limiting).

## License

[MIT](LICENSE) © 2026 Pascal Borkenhagen
