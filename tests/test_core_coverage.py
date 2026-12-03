"""Import-time behaviour of app.main / app.database, plus small core gaps.

``app.main`` and ``app.database`` make their decisions at import time (startup
guards, optional middleware, additive migrations, SQLite pragmas). Re-importing
them in this process would replace the shared ``app`` object other test files
attach ``dependency_overrides`` to, so every import-time scenario runs in a
child interpreter with its own SQLite file.

Child processes are not measured by pytest-cov on their own. When coverage is
active in this process, ``_run_child`` points the child at a generated rcfile
via ``COVERAGE_PROCESS_START`` (honoured by coverage's ``a1_coverage.pth``); the
child writes a parallel data file next to ours and pytest-cov combines it at the
end of the run. Without ``--cov`` nothing extra is written.
"""
import os
import sqlite3
import subprocess
import sys
import textwrap

import coverage
import pytest
from fastapi.testclient import TestClient
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from app import ratelimit
from app.models import FilterMode

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# A valid Basic-mode environment for children; scenarios override pieces of it.
_OAUTH_VARS = (
    "OAUTH_ENABLED_PROVIDERS", "GITHUB_CLIENT_ID", "GITHUB_CLIENT_SECRET",
    "MICROSOFT_CLIENT_ID", "MICROSOFT_CLIENT_SECRET", "SESSION_SECRET", "BASE_URL",
)


def _coverage_env(tmp_path) -> dict:
    """Env that makes a child interpreter record coverage into our data set."""
    current = coverage.Coverage.current()
    if current is None:
        return {}
    rcfile = tmp_path / "child-coverage.rc"
    rcfile.write_text(textwrap.dedent(f"""\
        [run]
        source = app
        branch = {current.config.branch}
        parallel = true
        data_file = {os.path.abspath(current.config.data_file)}
    """))
    return {"COVERAGE_PROCESS_START": str(rcfile)}


def _run_child(tmp_path, script: str, **env_overrides) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k not in _OAUTH_VARS}
    env["DATABASE_URL"] = f"sqlite:///{(tmp_path / 'child.db').as_posix()}"
    env.update(_coverage_env(tmp_path))
    env.update(env_overrides)
    return subprocess.run(
        [sys.executable, "-c", textwrap.dedent(script)],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=60,
    )


# ── app.main startup guards ─────────────────────────────────────────────────
def test_basic_mode_refuses_empty_admin_password(tmp_path):
    result = _run_child(tmp_path, "import app.main", ADMIN_PASSWORD="")
    assert result.returncode != 0
    assert "RuntimeError" in result.stderr and "ADMIN_PASSWORD is unset" in result.stderr


def test_oauth_mode_requires_session_secret(tmp_path):
    result = _run_child(
        tmp_path, "import app.main",
        OAUTH_ENABLED_PROVIDERS="github", GITHUB_CLIENT_ID="cid",
    )
    assert result.returncode != 0
    assert "SESSION_SECRET must be set" in result.stderr


def test_oauth_mode_requires_a_provider_with_credentials(tmp_path):
    # Provider enabled, but no GITHUB_CLIENT_ID -> nothing registered.
    result = _run_child(
        tmp_path, "import app.main",
        OAUTH_ENABLED_PROVIDERS="github", SESSION_SECRET="s" * 48,
    )
    assert result.returncode != 0
    assert "no provider has credentials" in result.stderr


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
    print("PRAGMAS", hasattr(d, "_set_sqlite_pragmas"), mode)
"""


def test_sqlite_engine_enables_wal(tmp_path):
    result = _run_child(tmp_path, _JOURNAL_PROBE)
    assert "PRAGMAS True wal" in result.stdout, result.stderr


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
    assert "PRAGMAS False delete" in result.stdout, result.stderr


# ── Small core gaps ─────────────────────────────────────────────────────────
def test_filter_mode_str_is_its_value():
    # Templates and log lines render the enum via str(); it must be the raw value.
    assert str(FilterMode.errors_only) == "errors_only"
    assert f"{FilterMode.off}" == "off"


@pytest.fixture
def clean_hits():
    ratelimit._hits.clear()
    yield
    ratelimit._hits.clear()


def test_ratelimit_login_bucket_covers_login_and_oauth_paths(clean_hits, monkeypatch):
    monkeypatch.setattr(ratelimit, "LOGIN_LIMIT", 2)

    async def ep(request):
        return PlainTextResponse("ok")

    sub = Starlette(routes=[
        Route("/login", ep), Route("/auth/github/login", ep), Route("/webhook/x", ep),
    ])
    sub.add_middleware(ratelimit.RateLimitMiddleware)
    client = TestClient(sub)

    assert client.get("/login").status_code == 200
    assert client.get("/auth/github/login").status_code == 200
    # /login and /auth/* share one bucket: the third hit is throttled...
    r = client.get("/auth/github/login")
    assert r.status_code == 429 and r.json() == {"detail": "rate limit exceeded"}
    assert client.get("/login").status_code == 429
    # ...while the webhook bucket is independent.
    assert client.get("/webhook/x").status_code == 200
