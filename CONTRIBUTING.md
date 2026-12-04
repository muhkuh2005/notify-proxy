# Contributing

Thanks for your interest in improving notify-proxy!

## Development setup

Requirements: Python 3.12 or newer (CI tests 3.12 and 3.14), `make`. On
Debian/Ubuntu also `python3-venv` (`sudo apt install python3-venv`). If
`python3` is older than 3.12, pick the interpreter: `make install
VENV_PYTHON=python3.12`. No other
services: the app uses a local SQLite file. Docker is only needed for
`make build` and `make smoke` (which also needs `curl`).

```bash
make install   # python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
make dev       # uvicorn with --reload on http://127.0.0.1:8000
```

`make dev` sets two local defaults unless you export your own values:

- `ADMIN_PASSWORD=dev` — log in to `/admin` as `admin` / `dev`.
- `DATABASE_URL=sqlite:///./notify-proxy.db` — a SQLite file in the repo root
  (ignored by git). The production default `/data/notify-proxy.db` only exists
  inside the Docker volume.

Run `make help` for all targets. Without `make`, the commands are in the
[`Makefile`](Makefile).

## Checks

```bash
make lint   # ruff check (rules in pyproject.toml)
make test   # pytest with the 99 % coverage gate (lines and branches)
make smoke  # build the Docker image, start it and check /health and /admin
```

CI runs exactly these three targets on every pull request. Nothing runs on
commit; run `make lint` and `make test` before you push, and `make smoke`
when you change the Dockerfile or the dependencies.

## Pull requests

- Keep changes focused; one logical change per PR.
- Add or update tests for behavior changes.
- Make sure `make lint` and `make test` pass locally before pushing.
- Use [Conventional Commits](https://www.conventionalcommits.org/) for commit
  messages (e.g. `fix(webhook): ...`, `feat(admin): ...`).

## Dependency updates

Dependabot opens weekly PRs for pip, GitHub Actions and the Docker base image.
The [`Dependabot auto-merge`](.github/workflows/dependabot-auto-merge.yml)
workflow enables auto-merge on minor and patch updates; GitHub merges them once
the required checks pass. Major updates and Docker base-image updates need a
manual review and merge.

Auto-merge needs two repository settings, both set by an admin:

- **Settings → General → Allow auto-merge** is on.
- A branch protection rule or ruleset on `main` requires the status checks
  `Tests (py3.12)`, `Tests (py3.14)` and `Analyze (Python)`. Without required
  checks, auto-merge merges a PR as soon as it is enabled.

A merge made with the default `GITHUB_TOKEN` starts no `push` workflows, so
Build & Deploy does not run for it; the update ships with the next other push
to `main`. To deploy auto-merged updates right away, store a PAT or GitHub App
token with contents and pull-requests write access as the **Dependabot** secret
`AUTOMERGE_TOKEN` (Settings → Secrets and variables → Dependabot).

## Reporting bugs / requesting features

Use the issue templates. For security issues, see [SECURITY.md](SECURITY.md) —
please do not file them as public issues.

## Never commit secrets

No tokens, passwords, real hostnames, or `.env` files. All configuration is via
environment variables (see [`.env.example`](.env.example)).
