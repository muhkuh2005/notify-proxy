"""Test environment setup.

These env vars must be set *before* `app` is imported, because
`app.database` reads `DATABASE_URL` and `app.main` enforces `ADMIN_PASSWORD`
at import time.
"""
import os
import shutil
import tempfile

# A fresh directory per test session: parallel runs (e.g. several git
# worktrees) never share or delete each other's SQLite file.
_TEST_DB_DIR = tempfile.mkdtemp(prefix="notify-proxy-test-")

os.environ.setdefault("ADMIN_PASSWORD", "test-password")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("COOLIFY_INCOMING_TOKEN", "test-incoming-token")
os.environ.setdefault("DATABASE_URL", f"sqlite:///{_TEST_DB_DIR}/notify_proxy_test.db")
os.environ.setdefault("LOG_LEVEL", "WARNING")
os.environ.setdefault("RATELIMIT_ENABLED", "false")  # deterministic tests

import pytest


@pytest.fixture(scope="session", autouse=True)
def _remove_test_db_dir():
    """Delete this session's SQLite directory once all tests have run."""
    yield
    shutil.rmtree(_TEST_DB_DIR, ignore_errors=True)
