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
# Every login-related variable of the parent is dropped, so a developer's own
# OAuth or proxy setup cannot change what a child boots with.
_LOGIN_VAR_PREFIXES = (
    "OAUTH_", "GITHUB_", "MICROSOFT_", "GITLAB_", "GOOGLE_", "OIDC_", "PROXY_AUTH_",
)
_LOGIN_VARS = ("SESSION_SECRET", "BASE_URL")


def _run_child(tmp_path, script: str, **env_overrides) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items()
           if k not in _LOGIN_VARS and not k.startswith(_LOGIN_VAR_PREFIXES)}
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


# ── OAuth providers registered from the environment ─────────────────────────
# Each child boots in OAuth mode, mocks the providers' HTTP endpoints with respx
# and checks what a browser sees: the login buttons and where /auth/<p>/login
# sends it. Session cookies are Secure (https BASE_URL), hence the https client.
_PROVIDER_PROBE = """
    import base64
    from urllib.parse import parse_qs, urlsplit

    import httpx
    import respx
    from fastapi.testclient import TestClient

    MS_META = "https://login.microsoftonline.com/{tenant}/v2.0/.well-known/openid-configuration"
    MS_AUTHORIZE = "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/authorize"
    mock = respx.mock(assert_all_called=False)
    mock.start()
    meta = mock.get(MS_META.format(tenant=TENANT)).mock(return_value=httpx.Response(200, json={
        "issuer": f"https://login.microsoftonline.com/{TENANT}/v2.0",
        "authorization_endpoint": MS_AUTHORIZE.format(tenant=TENANT),
        "token_endpoint": f"https://login.microsoftonline.com/{TENANT}/oauth2/v2.0/token",
        "jwks_uri": f"https://login.microsoftonline.com/{TENANT}/discovery/v2.0/keys",
    }))
    token = mock.post("https://github.com/login/oauth/access_token").mock(
        return_value=httpx.Response(200, json={"access_token": "gh-token", "token_type": "bearer"}))
    mock.get("https://api.github.com/user").mock(return_value=httpx.Response(
        200, json={"id": 4242, "login": "octocat", "email": "octo@example.com"}))

    from app.main import app

    c = TestClient(app, base_url="https://testserver")
    page = c.get("/login").text
    buttons = sorted(p for p in ("github", "microsoft", "gitlab") if f'href="/auth/{p}/login"' in page)
    print("BUTTONS", ",".join(buttons))

    def login(provider):
        r = c.get(f"/auth/{provider}/login", follow_redirects=False)
        if r.status_code != 302:
            return r.status_code, None, {}
        loc = r.headers["location"]
        return r.status_code, loc.split("?")[0], parse_qs(urlsplit(loc).query)

    print("GITLAB", login("gitlab")[0])
    status, url, q = login("microsoft")
    print("MICROSOFT", status, url == MS_AUTHORIZE.format(tenant=TENANT), meta.called,
          q.get("client_id"), q.get("scope"))
    status, url, q = login("github")
    print("GITHUB", status, url, q.get("client_id"), q.get("scope"), q.get("redirect_uri"))
    if status == 302:
        # Finish the GitHub login: the token request must carry the client secret.
        r = c.get("/auth/github/callback", params={"code": "c0de", "state": q["state"][0]},
                  follow_redirects=False)
        req = token.calls.last.request
        creds = req.headers.get("authorization", "")
        sent = base64.b64decode(creds.split()[-1]).decode() if creds else req.content.decode()
        print("CALLBACK", r.status_code, r.headers.get("location"), "gh-secret" in sent)
"""


def test_oauth_providers_with_credentials_are_offered_and_wired(tmp_path):
    result = _run_child(
        tmp_path, "TENANT = 'contoso'\n" + textwrap.dedent(_PROVIDER_PROBE),
        OAUTH_ENABLED_PROVIDERS="github,microsoft,gitlab", SESSION_SECRET="s" * 48,
        BASE_URL="https://notify.example.test",
        GITHUB_CLIENT_ID="gh-id", GITHUB_CLIENT_SECRET="gh-secret",
        MICROSOFT_CLIENT_ID="ms-id", MICROSOFT_CLIENT_SECRET="ms-secret", MICROSOFT_TENANT="contoso",
    )
    assert result.returncode == 0, result.stderr
    out = result.stdout
    # "gitlab" is enabled but has no client id: not offered, no login route.
    assert "BUTTONS github,microsoft\n" in out, result.stderr
    assert "GITLAB 404\n" in out
    assert "MICROSOFT 302 True True ['ms-id'] ['openid email profile']\n" in out
    assert ("GITHUB 302 https://github.com/login/oauth/authorize ['gh-id'] ['read:user user:email']"
            " ['https://notify.example.test/auth/github/callback']\n") in out
    # First user without an admin allowlist is bootstrapped to admin.
    assert "CALLBACK 303 /admin True\n" in out


def test_oauth_provider_without_client_id_is_skipped_and_tenant_defaults(tmp_path):
    result = _run_child(
        tmp_path, "TENANT = 'common'\n" + textwrap.dedent(_PROVIDER_PROBE),
        OAUTH_ENABLED_PROVIDERS="github,microsoft", SESSION_SECRET="s" * 48,
        BASE_URL="https://notify.example.test", MICROSOFT_CLIENT_ID="ms-id",
    )
    assert result.returncode == 0, result.stderr
    out = result.stdout
    assert "BUTTONS microsoft\n" in out, result.stderr
    assert "MICROSOFT 302 True True ['ms-id'] ['openid email profile']\n" in out
    assert "GITHUB 404 None None None None\n" in out



def test_v5_0_0_8_3_2_admin_blocked_during_live_session_is_refused_on_next_request(tmp_path):
    # Real OAuth login with a session cookie; the block lands in the database
    # while the session lives and must apply to the very next admin request.
    script = """
        from urllib.parse import parse_qs, urlsplit

        import httpx
        import respx
        from fastapi.testclient import TestClient

        mock = respx.mock(assert_all_called=False)
        mock.start()
        mock.post("https://github.com/login/oauth/access_token").mock(
            return_value=httpx.Response(200, json={"access_token": "gh-token", "token_type": "bearer"}))
        mock.get("https://api.github.com/user").mock(return_value=httpx.Response(
            200, json={"id": 4242, "login": "octocat", "email": "octo@example.com"}))

        from app.database import SessionLocal
        from app.main import app
        from app.models import User

        c = TestClient(app, base_url="https://testserver")
        r = c.get("/auth/github/login", follow_redirects=False)
        state = parse_qs(urlsplit(r.headers["location"]).query)["state"][0]
        r = c.get("/auth/github/callback", params={"code": "c0de", "state": state}, follow_redirects=False)
        print("LOGIN", r.status_code, r.headers.get("location"))
        print("BEFORE", c.get("/admin/users").status_code, c.get("/admin/settings").status_code)

        with SessionLocal() as db:
            db.query(User).filter(User.provider_sub == "4242").update({"status": "blocked"})
            db.commit()
        for path in ("/admin/users", "/admin/settings"):
            r = c.get(path, follow_redirects=False)
            detail = r.json().get("detail") if r.headers["content-type"] == "application/json" else "-"
            print("AFTER", path, r.status_code, detail)
    """
    result = _run_child(
        tmp_path, script,
        OAUTH_ENABLED_PROVIDERS="github", GITHUB_CLIENT_ID="gh-id", GITHUB_CLIENT_SECRET="gh-secret",
        SESSION_SECRET="s" * 48, BASE_URL="https://notify.example.test",
    )
    assert result.returncode == 0, result.stderr
    out = result.stdout
    assert "LOGIN 303 /admin\n" in out, result.stderr
    assert "BEFORE 200 200\n" in out
    assert "AFTER /admin/users 403 Account blocked\n" in out
    assert "AFTER /admin/settings 403 Account blocked\n" in out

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
