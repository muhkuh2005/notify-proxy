# Contributing

Thanks for your interest in improving notify-proxy!

## Development setup

Requirements: Python 3.12 or newer (CI tests 3.12 and 3.15, the version of the image), `make`. On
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

## Dependencies

Direct dependencies live in two input files; the `.txt` files are generated
locks that pin every package, transitive ones included, with hashes:

| Edit this             | Generated lock          | Used by                    |
| --------------------- | ----------------------- | -------------------------- |
| `requirements.in`     | `requirements.txt`      | Docker image               |
| `requirements-dev.in` | `requirements-dev.txt`  | `make install`, CI         |

Never edit a `.txt` lock by hand. To add, remove or change a direct
dependency, edit the `.in` file and run:

```bash
make lock                                    # keeps every other pin as it is
make lock PIP_COMPILE_ARGS="-P starlette"    # also moves one transitive package
```

`make lock` runs [pip-tools](https://pip-tools.pypa.io) (`pip-compile
--generate-hashes --strip-extras --allow-unsafe`) in its own `.lock-venv/` on
Python 3.12, the oldest supported version. If `python3.12` is not on your
`PATH`, pass it: `make lock LOCK_PYTHON=/path/to/python3.12`. The dev lock is
constrained to the runtime lock, so both resolve shared packages to the same
versions. Commit the `.in` and `.txt` changes together and keep the lock diff
limited to what you meant to change.

pip-compile writes the packages the machine it runs on needs, without
platform markers. Run `make lock` on Linux, the platform of CI and the Docker
image. The locks install on Linux and macOS; on Windows, use WSL.

Dependabot reads the same files, proposes updates for direct and transitive
packages, and regenerates both locks in its pull requests.

## Database schema changes

The schema is managed by [Alembic](https://alembic.sqlalchemy.org/); the
revisions live in `app/migrations/versions/`. The app upgrades its database to
the newest revision on every start, so never change the schema only in
`app/models.py`. After a model change, add a revision. Autogenerate against a
fresh, empty database file, not your long-lived `make dev` database (an old
database differs from the models in ways that are not part of your change):

```bash
rm -f /tmp/np-migrate.db
DATABASE_URL=sqlite:////tmp/np-migrate.db .venv/bin/alembic upgrade head   # fresh DB at head
DATABASE_URL=sqlite:////tmp/np-migrate.db .venv/bin/alembic revision --autogenerate -m "add foo to projects"
```

The CLI sorts the new file's imports with ruff. Review it before committing:
autogenerate misses some changes (e.g. renames). Changing a column's type or
constraints needs a table rebuild on SQLite; autogenerate writes those changes
as `with op.batch_alter_table(...)`, which does that. Add a test in
`tests/test_migrations.py` for anything that touches existing rows. `make test`
fails while a model change has no matching revision.

`0001_baseline` cannot be downgraded: it adopted databases that already held
data, and undoing it would drop every table.

## Pull requests

- Keep changes focused; one logical change per PR.
- Add or update tests for behavior changes.
- Make sure `make lint` and `make test` pass locally before pushing.
- Use [Conventional Commits](https://www.conventionalcommits.org/) for commit
  messages (e.g. `fix(webhook): ...`, `feat(admin): ...`).

## Dependency updates

Dependabot opens weekly PRs for pip, GitHub Actions and the Docker base image,
and security updates as they appear. The
[`Dependabot auto-merge`](.github/workflows/dependabot-auto-merge.yml) workflow
enables auto-merge on minor and patch updates of the Python packages; GitHub
merges them once the required checks pass, and the merge deploys like any other.

These stay manual:

- major updates (they get their own PR, outside the `python-deps` group);
- the Docker base image, because a new Python minor must come together with the
  CI matrix;
- GitHub Actions, because the actions of the deploy workflow run in no PR check.

Auto-merge is switched off again when someone other than Dependabot pushes to
the PR's branch, including the "Update branch" button. To bring a Dependabot PR
up to date, comment `@dependabot rebase` instead.

Auto-merge needs three things, all set by an admin:

- **Settings → General → Allow auto-merge** is on.
- Branch protection on `main` requires the status checks `Tests (py3.12)`,
  `Tests (py3.15)`, `Docker image smoke test` and `Analyze (Python)`. Without
  required checks, auto-merge merges a PR as soon as it is enabled.
- The **Dependabot** secret `AUTOMERGE_TOKEN` (Settings → Secrets and variables
  → Dependabot) holds a fine-grained personal access token for this repository
  with read and write access to "Contents" and "Pull requests". A merge made
  with the default `GITHUB_TOKEN` starts no `push` workflows, so neither CI on
  `main` nor Build & Deploy would run for it. Without the secret the workflow
  leaves the PR for a manual merge; with an expired token its job fails.

## Reporting bugs / requesting features

Use the issue templates. For security issues, see [SECURITY.md](SECURITY.md) —
please do not file them as public issues.

## Never commit secrets

No tokens, passwords, real hostnames, or `.env` files. All configuration is via
environment variables (see [`.env.example`](.env.example)).
