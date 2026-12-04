# Deployment

How the production instance is built, delivered and operated. Everything here
follows from files in this repository:

- [`docker-compose.yaml`](../docker-compose.yaml): the Coolify application
- [`Dockerfile`](../Dockerfile): the image
- [`.github/workflows/build-and-deploy.yml`](../.github/workflows/build-and-deploy.yml): build, attest, deploy
- [`.github/actions/coolify-deploy/action.yml`](../.github/actions/coolify-deploy/action.yml): deploy trigger and polling

Values the repository does not contain (host names, domains, UUIDs, tokens)
are marked **set in Coolify UI** or **set in GitHub settings**. Look them up
there; this document does not record them.

For the app's own configuration (all environment variables, login modes) see
the [README](../README.md#configuration).

## Overview

```mermaid
flowchart LR
    dev[Push to main] --> build
    subgraph GitHub Actions
        build[build: docker buildx] --> attest[attest: SBOM + provenance]
        build --> deploy[deploy: coolify-deploy action]
    end
    build -- ":SHA and :main" --> reg[(REGISTRY_URL/notify-proxy)]
    build -- ":SHA and :main" --> ghcr[(ghcr.io/muhkuh2005/notify-proxy)]
    attest -- attestations --> ghcr
    deploy -- "POST deploy webhook" --> coolify[Coolify API]
    deploy -- "poll /api/v1/deployments/UUID" --> coolify
    coolify -- "compose up, pull NOTIFY_PROXY_IMAGE" --> app[notify-proxy container]
    reg -.-> app
    ghcr -.-> app
    traefik[Coolify proxy / Traefik] -- "network coolify, port 8000" --> app
    app --- vol[(volume data -> /data)]
    coolify -- "notification webhook" --> traefik
```

- The container runs `uvicorn` on port 8000. It publishes no host port
  (`expose: 8000` only); traffic arrives through the Coolify proxy (Traefik).
- The container joins two networks: `notify_proxy_network` (the compose
  default network) and the external `coolify` network, which the Coolify proxy
  is attached to. The label `traefik.docker.network=coolify` pins Traefik to
  the `coolify` network; without it Traefik may pick the container's address
  on `notify_proxy_network`, which it cannot reach, and answer with a gateway
  timeout.
- The label `traefik.http.services.notify-proxy.loadbalancer.server.port=8000`
  tells Traefik the backend port. The domain and the router are **set in
  Coolify UI**; the compose file carries no router labels.
- SQLite lives in the named volume `data`, mounted at `/data`
  (`DATABASE_URL=sqlite:////data/notify-proxy.db`).
- The compose healthcheck calls `GET /health` every 10 s.
- Coolify itself sends its deployment notifications to the app's
  `/webhook/coolify/<COOLIFY_INCOMING_TOKEN>` endpoint through the proxy.

## Setting up a new instance

1. **Coolify application.** In Coolify create a resource of type *Docker
   Compose* from this repository and use `docker-compose.yaml` as the compose
   file. Server, project and environment are **set in Coolify UI**. The compose
   file expects the external network `coolify`, which exists on a server
   managed by Coolify.

2. **Image.** Set `NOTIFY_PROXY_IMAGE` in the application's environment
   variables (**set in Coolify UI**). Without it the compose file falls back to
   `ghcr.io/your-org/notify-proxy:main`, which does not exist. The pipeline
   pushes to two registries, pick one:
   - `ghcr.io/muhkuh2005/notify-proxy:main` (the public mirror with signed
     attestations, see [Prebuilt image](../README.md#prebuilt-image)), or
   - `<REGISTRY_URL>/notify-proxy:main` (the registry from the `REGISTRY_URL`
     secret). If that registry needs a login, the Coolify server must be able
     to pull from it; that is configured on the server, not in this repository.

   `pull_policy: always` makes every deploy pull the tag again, so `:main`
   always resolves to the latest build.

3. **Domain.** Assign the public domain to the `app` service (**set in Coolify
   UI**). Use HTTPS: HTTP Basic Auth sends the credentials with every request.

4. **Environment variables** (**set in Coolify UI**). The compose file passes
   through the variables below. Required or strongly recommended for
   production:

   | Variable | Why |
   |---|---|
   | `ADMIN_PASSWORD` | Required in Basic Auth mode; the app refuses to start without it or with `changeme`. |
   | `COOLIFY_INCOMING_TOKEN` | Enables `/webhook/coolify/{token}`; without it the endpoint returns 404. Generate a long random value. |
   | `COOLIFY_BASE_URL`, `COOLIFY_TOKEN` | Enable *Sync from Coolify* in the admin UI. `COOLIFY_TOKEN` here is a Coolify API token for the app; it is a different variable from the pipeline secret of the same name, although both can hold a token of the same Coolify instance. |
   | Login mode variables | Basic Auth (default), OAuth/OIDC or proxy login; see [Authentication](#authentication-options). |

   All other variables in the compose file are optional; defaults and meaning
   are in the [README](../README.md#configuration).

   > `TOKEN_ENCRYPTION_KEY` (encrypts bot tokens, webhook URLs and SMTP
   > passwords at rest) and the `PROXY_AUTH_*_HEADER` / `OIDC_AUTHENTIK_SCOPE`
   > variables are read by the app but are **not** listed under `environment:`
   > in `docker-compose.yaml`, and the service has no `env_file`. The container
   > receives only the listed variables, so setting these in Coolify UI has no
   > effect until the compose file lists them.

5. **First deploy.** Deploy once from Coolify UI, then open
   `https://<domain>/health`; it answers `{"status":"ok"}`.

6. **Coolify notification webhook.** Log in to `/admin` as an admin. With
   `COOLIFY_INCOMING_TOKEN` set, the *Projects* page shows the full webhook URL
   with a copy button. In Coolify open **Team Settings → Notifications →
   Webhook** and paste it. The URL has the form
   `https://<domain>/webhook/coolify/<COOLIFY_INCOMING_TOKEN>`.

7. **Projects.** Click *Sync from Coolify* (needs `COOLIFY_BASE_URL` and
   `COOLIFY_TOKEN`) and attach destinations to each project.

8. **Pipeline.** Set the GitHub secrets and variables from the next section and
   copy the application's deploy webhook URL from Coolify into
   `COOLIFY_NOTIFY_PROXY_WEBHOOK`. From then on every push to `main` deploys.

## Pipeline secrets and variables

Set in the GitHub repository under **Settings → Secrets and variables →
Actions**.

| Name | Kind | Used by | Purpose |
|---|---|---|---|
| `REGISTRY_URL` | secret | `build` | Host (and optional path) of the private registry. The image is pushed as `${REGISTRY_URL}/notify-proxy:<sha>` and `:main`. |
| `REGISTRY_USER` | secret | `build` | User for `docker login` to `REGISTRY_URL`. |
| `REGISTRY_PASS` | secret | `build` | Password or token for `docker login` to `REGISTRY_URL`. |
| `COOLIFY_NOTIFY_PROXY_WEBHOOK` | secret | `deploy` | Deploy webhook URL of the Coolify application (form `https://<coolify>/api/v1/deploy?uuid=...`, shown in Coolify UI under the application's webhook settings). Empty: the deploy step logs a warning and succeeds without deploying. |
| `COOLIFY_TOKEN` | secret | `deploy` | Coolify API token, sent as `Authorization: Bearer` on the trigger and on every status poll. Needs permission to deploy the application and read its deployments. |
| `RUNNER_LABELS` | variable | all jobs | JSON value for `runs-on`, e.g. `"ubuntu-latest"` or `["self-hosted","linux"]`. Unset: `ubuntu-latest`. The build cache lives in `/var/cache/buildkit/notify-proxy` on the runner, so a persistent self-hosted runner keeps it between runs. |
| `GITHUB_TOKEN` | automatic | `build`, `attest` | Pushes to `ghcr.io` and stores the attestations. Nothing to set; the jobs request `packages: write` (and `id-token`, `attestations`, `artifact-metadata` for `attest`). |

The jobs run only in `muhkuh2005/notify-proxy`; forks skip them because they
lack these secrets.

## What a deploy does

Trigger: a push to `main` that changes anything other than `*.md` files or
`.gitignore`, or a manual run (**Actions → Build & Deploy → Run workflow**).
A newer run on the same branch cancels a running one.

1. **build** checks out the commit and builds `linux/amd64` with BuildKit,
   passing the commit as `SOURCE_COMMIT` (image label
   `org.opencontainers.image.revision`). It pushes four tags in one go:
   `${REGISTRY_URL}/notify-proxy:<sha>`, `${REGISTRY_URL}/notify-proxy:main`,
   `ghcr.io/muhkuh2005/notify-proxy:<sha>` and
   `ghcr.io/muhkuh2005/notify-proxy:main`. `<sha>` is the full 40-character
   commit SHA. All four tags point to the same manifest digest, which the job
   exports.
2. **attest** (parallel to deploy) generates a CycloneDX SBOM for the GHCR
   image and pushes signed build-provenance and SBOM attestations. A failure
   here does not block the deploy.
3. **deploy** runs the `coolify-deploy` composite action:
   1. `POST` to `COOLIFY_NOTIFY_PROXY_WEBHOOK` with the bearer token
      (redirects keep the `POST`; Coolify 4.2.0 rejects `GET` there).
   2. Reads the `deployment_uuid` from the response; no UUID fails the job.
   3. Polls `<coolify>/api/v1/deployments/<uuid>` every 5 s, up to 144 times.
      `finished` passes the job; `failed`, `failed-with-errors`, `error`,
      `cancelled` and `cancelled-by-user` fail it. Note that the job's
      `timeout-minutes: 10` ends it before the action's own 12-minute limit.
4. Coolify runs the compose deployment: it pulls `NOTIFY_PROXY_IMAGE` again
   (`pull_policy: always`) and replaces the container. The data volume stays.

The deploy job does not pass an image tag to Coolify. What runs afterwards is
whatever `NOTIFY_PROXY_IMAGE` points to at that moment.

## Deploying or rolling back a specific image

Every build is kept under its commit SHA, so any earlier commit on `main` can
be deployed again without rebuilding.

1. Find the full commit SHA (`git log`, or the *Build & Deploy* run of that
   commit). Optionally verify the image:
   ```bash
   gh attestation verify oci://ghcr.io/muhkuh2005/notify-proxy:<sha> --repo muhkuh2005/notify-proxy
   ```
2. Back up the `/data` volume (see [Backup](#backup)).
3. Set `NOTIFY_PROXY_IMAGE` to the SHA tag in Coolify UI, e.g.
   `ghcr.io/muhkuh2005/notify-proxy:<sha>` (or the same tag on
   `REGISTRY_URL`).
4. Redeploy the application in Coolify UI (or re-run the *deploy* job).
5. Check `/health` and the image label:
   `docker inspect --format '{{ index .Config.Labels "org.opencontainers.image.revision" }}' <container>`.

While `NOTIFY_PROXY_IMAGE` is pinned to a SHA, later pushes to `main` still
build and still trigger Coolify, but Coolify redeploys the pinned image. To
follow `main` again, set `NOTIFY_PROXY_IMAGE` back to the `:main` tag and
redeploy.

Database schema: on start the app creates missing tables and adds missing
columns; it never drops or rewrites them. An older image therefore usually
runs on a newer database and ignores the extra columns, but nothing tests that
combination. Restore the backup from step 2 if the older image misbehaves.

## Rotating tokens

### `COOLIFY_INCOMING_TOKEN` (central Coolify webhook)

The app reads the token once at start.

1. Generate a new value, e.g. `python -c "import secrets; print(secrets.token_urlsafe(32))"`.
2. Set it as `COOLIFY_INCOMING_TOKEN` in Coolify UI and redeploy the
   application. From the restart on, the old URL answers 404.
3. Copy the new URL from the *Projects* page in `/admin` and paste it into
   **Team Settings → Notifications → Webhook** in Coolify.

Coolify notifications sent between step 2 and step 3 are rejected and lost,
including the notification for the redeploy itself.

### Per-project webhook tokens

For `/webhook/{token}`: open the project in `/admin` and click **Regenerate
token** (admins only). The old URL stops working immediately; update every
sender with the new URL shown on the project page. The action is written to
the audit log as `project.token_regenerated`.

### Pipeline secrets

`COOLIFY_TOKEN` and `REGISTRY_PASS`: create the new credential in Coolify or
the registry, update the GitHub secret, run the workflow manually to confirm,
then revoke the old credential. If the app's own `COOLIFY_TOKEN` variable
holds the same token, update it in Coolify UI as well and redeploy.

## Authentication options

The production compose file supports three login modes; which one is active
depends on the environment variables (**set in Coolify UI**):

- **HTTP Basic Auth** (default): `ADMIN_USER` / `ADMIN_PASSWORD`.
- **OAuth/OIDC**, including Authentik as an OIDC provider:
  `OAUTH_ENABLED_PROVIDERS`, `SESSION_SECRET`, `BASE_URL` and the provider
  variables. The compose file passes the variables for GitHub, Microsoft,
  Google, GitLab and one generic OIDC provider named `authentik`.
- **Authentik forward auth** (proxy login): Authentik authenticates every
  request at the proxy, for example with a Traefik `forwardAuth` middleware
  on the Coolify proxy; the app reads the identity from the `X-authentik-*`
  headers. Set `PROXY_AUTH_ENABLED=true`, `PROXY_AUTH_TRUSTED_PROXIES` and
  optionally `PROXY_AUTH_LOGOUT_URL`. The middleware and its labels are not
  part of `docker-compose.yaml`; they are **set in Coolify UI** or in the
  proxy configuration. Exclude `/webhook/*` and `/health` from forward auth,
  otherwise Coolify's notifications and the healthcheck fail.

Proxy login has security requirements that the operator must meet (exact
trusted address, header stripping, the shared `coolify` network). Read
[Authentik as an authenticating proxy](../README.md#authentik-as-an-authenticating-proxy-forward-auth)
before enabling it.

## Backup

All state is in the `data` volume at `/data`: the SQLite database with
projects, bots, destinations, users and the audit log. Coolify prefixes the
volume name with the application's identifier; the actual name is shown in
Coolify UI under the application's storages.

- Back up the volume regularly and before every rollback. A consistent copy
  of the running database can be taken with Python's SQLite backup API inside
  the container:
  ```bash
  docker exec <container> python -c "import sqlite3; s = sqlite3.connect('/data/notify-proxy.db'); d = sqlite3.connect('/data/notify-proxy.backup.db'); s.backup(d); d.close()"
  ```
  then copy `/data/notify-proxy.backup.db` off the server.
- If `TOKEN_ENCRYPTION_KEY` is set, back it up separately. Without the same
  key the encrypted columns in a restored database cannot be read.
- The backup contains bot tokens, webhook URLs and SMTP passwords (in plain
  text when `TOKEN_ENCRYPTION_KEY` is not set). Store it like a secret.
