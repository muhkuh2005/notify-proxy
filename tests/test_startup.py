"""Import-time behaviour of app.main / app.database.

``app.main`` and ``app.database`` make their decisions at import time (optional
middleware, schema migrations, SQLite pragmas). Re-importing
them in this process would replace the shared ``app`` object other test files
attach ``dependency_overrides`` to, so every import-time scenario runs in a
child interpreter with its own SQLite file.

``_run_child`` records the child's coverage via ``tests/child_coverage.py``.
"""
import os
import sqlite3
import subprocess
import sys
import textwrap

from tests.child_coverage import coverage_env

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# A valid Basic-mode environment for children; scenarios override pieces of it.
_OAUTH_VARS = (
    "OAUTH_ENABLED_PROVIDERS", "GITHUB_CLIENT_ID", "GITHUB_CLIENT_SECRET",
    "MICROSOFT_CLIENT_ID", "MICROSOFT_CLIENT_SECRET", "SESSION_SECRET", "BASE_URL",
)


def _run_child(tmp_path, script: str, **env_overrides) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k not in _OAUTH_VARS}
    env["DATABASE_URL"] = f"sqlite:///{(tmp_path / 'child.db').as_posix()}"
    env.update(coverage_env(tmp_path))
    env.update(env_overrides)
    return subprocess.run(
        [sys.executable, "-c", textwrap.dedent(script)],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=60,
    )


# ── app.main boot wiring ─────────────────────────────────────────────────────
# The startup guards themselves are unit-tested on Settings in tests/test_config.py;
# tests/test_password_guard.py keeps a real refused boot.
def test_oauth_mode_boots_with_session_and_ratelimit_middleware(tmp_path):
    # OAuth mode does not need ADMIN_PASSWORD; an https BASE_URL makes the
    # session cookie Secure, and the enabled rate limiter throttles /login.
    script = """
        from fastapi.testclient import TestClient
        from starlette.middleware.sessions import SessionMiddleware
        from app.main import app
        from app.ratelimit import RateLimitMiddleware

        mw = {m.cls: m.kwargs for m in app.user_middleware}
        assert mw[SessionMiddleware]["https_only"] is True, mw
        assert mw[SessionMiddleware]["same_site"] == "lax", mw
        assert RateLimitMiddleware in mw, mw

        c = TestClient(app)
        codes = [c.get("/login").status_code for _ in range(3)]
        assert codes == [200, 200, 429], codes
        assert c.get("/health").status_code == 200  # unthrottled path
        print("BOOT_OK")
    """
    result = _run_child(
        tmp_path, script,
        OAUTH_ENABLED_PROVIDERS="github", GITHUB_CLIENT_ID="cid", GITHUB_CLIENT_SECRET="sec",
        SESSION_SECRET="s" * 48, BASE_URL="https://notify.example.test",
        RATELIMIT_ENABLED="true", RATELIMIT_LOGIN_PER_MIN="2", ADMIN_PASSWORD="",
    )
    assert "BOOT_OK" in result.stdout, result.stderr


def test_startup_migrates_legacy_projects_table(tmp_path):
    # A database from an early release: `projects` without the later columns.
    db_file = tmp_path / "child.db"
    with sqlite3.connect(db_file) as conn:
        conn.execute(
            "CREATE TABLE projects (id INTEGER PRIMARY KEY, name VARCHAR(128) NOT NULL UNIQUE,"
            " token VARCHAR(64) NOT NULL UNIQUE, created_at DATETIME)"
        )
        conn.execute("INSERT INTO projects (name, token) VALUES ('legacy', 'tok-legacy')")

    result = _run_child(tmp_path, "import app.main")
    assert result.returncode == 0, result.stderr

    with sqlite3.connect(db_file) as conn:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(projects)")}
        row = conn.execute(
            "SELECT name, is_default, filter_mode, event_filter FROM projects"
        ).fetchone()
    assert {"coolify_uuid", "is_default", "filter_mode", "coolify_server_uuid",
            "coolify_project_name", "event_filter"} <= cols
    # The existing row survives and picks up the column defaults.
    assert row == ("legacy", 0, "all", "all")


# ── app.database engine setup ───────────────────────────────────────────────
_JOURNAL_PROBE = """
    from sqlalchemy import text
    import app.database as d
    with d.engine.connect() as conn:
        mode = conn.execute(text("PRAGMA journal_mode")).scalar()
        sync = conn.execute(text("PRAGMA synchronous")).scalar()
    import sqlite3
    default_sync = sqlite3.connect(":memory:").execute("PRAGMA synchronous").fetchone()[0]
    print("PRAGMAS", mode, sync, "default", default_sync)
"""


def test_sqlite_engine_enables_wal(tmp_path):
    result = _run_child(tmp_path, _JOURNAL_PROBE)
    # WAL journal and synchronous=NORMAL (1) are applied on every connection.
    assert "PRAGMAS wal 1 default" in result.stdout, result.stderr


def test_non_sqlite_url_skips_sqlite_pragmas(tmp_path):
    # Register a dialect under a non-"sqlite" name (backed by pysqlite, so no
    # server or extra driver is needed): the engine must be built without the
    # SQLite-only connect args and WAL/synchronous pragma listener.
    script = textwrap.dedent("""
        from sqlalchemy.dialects import registry
        registry.register("probedb", "sqlalchemy.dialects.sqlite.pysqlite", "SQLiteDialect_pysqlite")
    """) + textwrap.dedent(_JOURNAL_PROBE)
    result = _run_child(
        tmp_path, script, DATABASE_URL=f"probedb:///{(tmp_path / 'probe.db').as_posix()}",
    )
    # No pragmas applied: rollback journal and the library's default synchronous.
    line = next((x for x in result.stdout.splitlines() if x.startswith("PRAGMAS")), None)
    assert line, result.stderr
    _, mode, sync, _, default_sync = line.split()
    assert (mode, sync) == ("delete", default_sync), result.stderr
