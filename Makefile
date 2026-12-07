# Named entry points for local work. CI runs `make lint`, `make test` and
# `make smoke`, so whatever passes here passes there.

# Use the project venv when it exists, otherwise the active interpreter
# (CI installs into the runner's Python directly). `:=` instead of `?=`: a
# PYTHON variable in the shell environment (set by some toolchains) must not
# bypass the venv. `make test PYTHON=...` on the command line still works.
PYTHON := $(if $(wildcard .venv/bin/python),.venv/bin/python,python3)

# Interpreter that creates .venv, e.g. `make install VENV_PYTHON=python3.12`.
VENV_PYTHON ?= python3

PORT ?= 8000

# `make lock` resolves on Linux and the oldest supported Python: pip-compile
# writes only the packages the compiling interpreter and OS need (no markers),
# so a 3.12 lock carries every backport 3.12 needs. CI installs the dev lock on
# 3.12 and 3.14. pip-tools lives in its own venv, outside the locks; the
# `stable` extra caps pip at a version this pip-tools release supports.
LOCK_PYTHON ?= python3.12
PIP_TOOLS_VERSION := 7.7.0
PIP_COMPILE := .lock-venv/bin/pip-compile --generate-hashes --strip-extras --allow-unsafe --quiet $(PIP_COMPILE_ARGS)

.PHONY: help install dev test lint lint-fix lock build smoke

help: ## List targets
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  make %-9s %s\n", $$1, $$2}'

install: ## Create .venv and install runtime + dev dependencies
	@$(VENV_PYTHON) -c 'import sys; sys.exit(0 if sys.version_info >= (3, 12) else "Python 3.12+ required, $(VENV_PYTHON) is " + sys.version.split()[0] + ". Run: make install VENV_PYTHON=python3.12")'
	$(VENV_PYTHON) -m venv .venv
	.venv/bin/pip install -r requirements-dev.txt

# Local defaults (admin password "dev", SQLite file in the repo root) apply
# only here and only when the variables are not already set.
dev: ## Run the app with auto-reload on http://127.0.0.1:8000 (PORT=… to change)
	ADMIN_PASSWORD="$${ADMIN_PASSWORD:-dev}" \
	DATABASE_URL="$${DATABASE_URL:-sqlite:///./notify-proxy.db}" \
	$(PYTHON) -m uvicorn app.main:app --reload --port $(PORT) --no-proxy-headers

test: ## Run the test suite with the CI coverage gate
	$(PYTHON) -m pytest -q --cov=app --cov-branch --cov-report=term-missing --cov-fail-under=99

lint: ## Lint with ruff (same rules as CI)
	$(PYTHON) -m ruff check .

lint-fix: ## Apply ruff's safe autofixes
	$(PYTHON) -m ruff check --fix .

lock: ## Regenerate requirements*.txt from requirements*.in (PIP_COMPILE_ARGS=…)
	@$(LOCK_PYTHON) -c 'import sys; sys.exit(0 if sys.version_info[:2] == (3, 12) else "Locks are compiled on Python 3.12, $(LOCK_PYTHON) is " + sys.version.split()[0] + ". Run: make lock LOCK_PYTHON=/path/to/python3.12")'
	@test -x .lock-venv/bin/pip-compile && .lock-venv/bin/python -c 'import sys; sys.exit(sys.version_info[:2] != (3, 12))' \
		|| $(LOCK_PYTHON) -m venv --clear .lock-venv
	.lock-venv/bin/pip install --quiet "pip-tools[stable]==$(PIP_TOOLS_VERSION)"
	$(PIP_COMPILE) --output-file=requirements.txt requirements.in
	$(PIP_COMPILE) --output-file=requirements-dev.txt requirements-dev.in

build: ## Build the Docker image as notify-proxy:local
	docker build -t notify-proxy:local .

smoke: ## Build the image, run it and check /health and /admin (needs Docker)
	scripts/smoke-test.sh
