"""Test environment setup.

These env vars must be set *before* `app` is imported, because
`app.database` reads `DATABASE_URL` and `app.main` enforces `ADMIN_PASSWORD`
at import time.
"""
import atexit
import os
import shutil
import tempfile

# A fresh directory per test session: parallel runs (e.g. several git
# worktrees) never share or delete each other's SQLite file. Removed at
# interpreter exit, so aborted or failed-collection runs clean up too.
_TEST_DB_DIR = tempfile.mkdtemp(prefix="notify-proxy-test-")
atexit.register(shutil.rmtree, _TEST_DB_DIR, ignore_errors=True)

# Always overridden, never `setdefault`: the tests delete rows, so an exported
# DATABASE_URL (e.g. the one used for `make dev`) must never reach them.
os.environ["DATABASE_URL"] = f"sqlite:///{_TEST_DB_DIR}/notify_proxy_test.db"

os.environ.setdefault("ADMIN_PASSWORD", "test-password")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("COOLIFY_INCOMING_TOKEN", "test-incoming-token")
os.environ.setdefault("LOG_LEVEL", "WARNING")
os.environ.setdefault("RATELIMIT_ENABLED", "false")  # deterministic tests

import dataclasses  # noqa: E402  (after the env setup above, like every app import)

import pytest  # noqa: E402

from app import config  # noqa: E402


@pytest.fixture
def override_settings():
    """Change fields of the active `Settings` for one test.

    ``override_settings(admin_user=...)`` replaces the given fields on top of
    the current settings, so several calls in one test add up; the original
    settings come back after the test.
    """
    original = config.get_settings()

    def apply(**changes) -> config.Settings:
        updated = dataclasses.replace(config.get_settings(), **changes)
        config.set_settings(updated)
        return updated

    yield apply
    config.set_settings(original)
