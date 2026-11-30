# Named entry points for local work. CI runs `make lint` and `make test`,
# so whatever passes here passes there.

# Use the project venv when it exists, otherwise the active interpreter
# (CI installs into the runner's Python directly).
PYTHON ?= $(if $(wildcard .venv/bin/python),.venv/bin/python,python3)

PORT ?= 8000

.PHONY: help install dev test lint lint-fix build

help: ## List targets
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  make %-9s %s\n", $$1, $$2}'

install: ## Create .venv and install runtime + dev dependencies
	python3 -m venv .venv
	.venv/bin/pip install -r requirements-dev.txt

# Local defaults (admin password "dev", SQLite file in the repo root) apply
# only here and only when the variables are not already set.
dev: ## Run the app with auto-reload on http://127.0.0.1:8000 (PORT=… to change)
	ADMIN_PASSWORD="$${ADMIN_PASSWORD:-dev}" \
	DATABASE_URL="$${DATABASE_URL:-sqlite:///./notify-proxy.db}" \
	$(PYTHON) -m uvicorn app.main:app --reload --port $(PORT)

test: ## Run the test suite with the CI coverage gate
	$(PYTHON) -m pytest -q --cov=app --cov-report=term-missing --cov-fail-under=72

lint: ## Lint with ruff (same rules as CI)
	$(PYTHON) -m ruff check .

lint-fix: ## Apply ruff's safe autofixes
	$(PYTHON) -m ruff check --fix .

build: ## Build the Docker image as notify-proxy:local
	docker build -t notify-proxy:local .
