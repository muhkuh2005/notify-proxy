"""Gaps in app/auth.py and app/routes/auth.py not covered by the other auth tests.

The suite imports the app in Basic mode. OAuth mode is switched on per test by
overriding ``oauth_enabled_providers`` in the settings (``oauth_enabled()`` reads
them at call time), as tests/test_oauth_flow.py does. Routes that touch ``request.session``
are called directly with a fake request; routes that do not are driven through
TestClient.
"""
import asyncio
import logging
import types

import pytest
from authlib.integrations.starlette_client import OAuth
from fastapi import HTTPException
from fastapi.responses import RedirectResponse
from fastapi.security import HTTPBasicCredentials
from fastapi.testclient import TestClient

from app import auth
from app.config import get_settings
from app.database import SessionLocal, get_db
from app.main import app
from app.models import User
from app.routes import auth as auth_routes

PREFIX = "cov-auth-"


# ── Fixtures / helpers ──────────────────────────────────────────────────────
def _cleanup(s):
    s.query(User).filter(User.provider_sub.like(f"{PREFIX}%")).delete(synchronize_session=False)
    s.commit()


@pytest.fixture
def db():
    s = SessionLocal()
    # Route handlers must share this exact session (one SQLite connection),
    # otherwise the test session and the request session deadlock each other.
    app.dependency_overrides[get_db] = lambda: s
    _cleanup(s)
    try:
        yield s
    finally:
        app.dependency_overrides.pop(get_db, None)
        s.rollback()
        _cleanup(s)
        s.close()


@pytest.fixture
def oauth_on(override_settings):
    override_settings(oauth_enabled_providers=("github", "microsoft"))
    assert auth.oauth_enabled()


@pytest.fixture
def client():
    return TestClient(app)


def _mk_user(db, sub, role="user", status="approved", email=None, name=None) -> User:
    u = User(provider="github", provider_sub=f"{PREFIX}{sub}", email=email or f"{sub}@example.com",
             name=name or sub, role=role, status=status)
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


def _req(session=None):
    return types.SimpleNamespace(session=session if session is not None else {})


def _basic(user=None, password=None) -> HTTPBasicCredentials:
    return HTTPBasicCredentials(
        username=get_settings().admin_user if user is None else user,
        password=get_settings().admin_password if password is None else password,
    )


class _FakeResp:
    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


class _FakeOAuthClient:
    """Stand-in for an authlib client; records what the routes ask of it."""

    def __init__(self, token=None, responses=None, userinfo=None, get_error=None):
        self.token = token or {}
        self.responses = responses or {}
        self.userinfo_payload = userinfo
        self.get_error = get_error
        self.redirect_uris = []
        self.userinfo_calls = 0

    async def authorize_redirect(self, request, redirect_uri):
        self.redirect_uris.append(str(redirect_uri))
        return RedirectResponse(url=f"https://provider.example/authorize?redirect_uri={redirect_uri}",
                                status_code=302)

    async def authorize_access_token(self, request):
        return self.token

    async def get(self, path, token=None):
        if self.get_error:
            raise self.get_error
        return _FakeResp(self.responses[path])

    async def userinfo(self, token=None):
        self.userinfo_calls += 1
        return self.userinfo_payload


# ── Provider registration ───────────────────────────────────────────────────
def test_register_providers_registers_configured_clients(monkeypatch, override_settings):
    fresh = OAuth()
    monkeypatch.setattr(auth, "oauth", fresh)  # never touch the real registry
    monkeypatch.setattr(auth, "PROVIDERS", {})
    override_settings(oauth_enabled_providers=("github", "microsoft", "gitlab"), env={
        "GITHUB_CLIENT_ID": "gh-id",
        "GITHUB_CLIENT_SECRET": "gh-secret",
        "MICROSOFT_CLIENT_ID": "ms-id",
        "MICROSOFT_CLIENT_SECRET": "ms-secret",
        "MICROSOFT_TENANT": "contoso",
    })

    auth._register_providers()

    gh = fresh.create_client("github")
    assert gh.client_id == "gh-id" and gh.client_secret == "gh-secret"
    assert gh.authorize_url == "https://github.com/login/oauth/authorize"
    assert gh.access_token_url == "https://github.com/login/oauth/access_token"
    assert gh.client_kwargs == {"scope": "read:user user:email"}

    ms = fresh.create_client("microsoft")
    assert ms.client_id == "ms-id" and ms.client_secret == "ms-secret"
    assert ms._server_metadata_url == (
        "https://login.microsoftonline.com/contoso/v2.0/.well-known/openid-configuration"
    )
    assert ms.client_kwargs == {"scope": "openid email profile"}

    # "gitlab" is enabled but has no integration: it is not offered at login.
    assert auth.available_providers() == ["github", "microsoft"]


def test_register_providers_skips_providers_without_client_id(monkeypatch, override_settings):
    fresh = OAuth()
    monkeypatch.setattr(auth, "oauth", fresh)
    monkeypatch.setattr(auth, "PROVIDERS", {})
    # No GITHUB_CLIENT_ID, no MICROSOFT_TENANT.
    override_settings(oauth_enabled_providers=("github", "microsoft"), env={"MICROSOFT_CLIENT_ID": "ms-id"})

    auth._register_providers()

    assert fresh.create_client("github") is None
    assert "/common/v2.0/" in fresh.create_client("microsoft")._server_metadata_url  # default tenant
    assert auth.available_providers() == ["microsoft"]


# ── upsert_user on an existing account ──────────────────────────────────────
def test_upsert_existing_keeps_profile_when_provider_omits_fields(db, override_settings):
    override_settings(oauth_admin_emails=frozenset({"boss@example.com"}))
    u = _mk_user(db, "keep", status="pending", email="old@example.com", name="Old Name")

    again = auth.upsert_user(db, "github", f"{PREFIX}keep", None, None)

    assert again.id == u.id
    assert again.email == "old@example.com" and again.name == "Old Name"
    assert again.role == "user" and again.status == "pending"
    assert again.last_login is not None


def test_upsert_existing_updates_profile_fields(db, override_settings):
    override_settings(oauth_admin_emails=frozenset({"boss@example.com"}))
    _mk_user(db, "upd", email="old@example.com", name="Old Name")

    again = auth.upsert_user(db, "github", f"{PREFIX}upd", "new@example.com", "New Name")

    assert again.email == "new@example.com" and again.name == "New Name"
    assert again.role == "user"  # not on the allowlist -> no promotion


def test_upsert_existing_pending_user_on_admin_allowlist_is_promoted(db, override_settings):
    override_settings(oauth_admin_emails=frozenset({"boss@example.com"}))
    _mk_user(db, "promote", status="pending", email="boss@example.com")

    again = auth.upsert_user(db, "github", f"{PREFIX}promote", "Boss@Example.com", "Boss",
                             email_verified=True)

    assert again.role == "admin" and again.status == "approved"


def test_upsert_existing_unverified_allowlist_email_is_not_promoted(db, override_settings):
    override_settings(oauth_admin_emails=frozenset({"boss@example.com"}))
    _mk_user(db, "unverified", status="pending", email="boss@example.com")

    again = auth.upsert_user(db, "github", f"{PREFIX}unverified", "boss@example.com", "Boss",
                             email_verified=False)

    assert again.role == "user" and again.status == "pending"


def test_upsert_allowlist_does_not_unblock_a_blocked_user(db, override_settings):
    override_settings(oauth_admin_emails=frozenset({"boss@example.com"}))
    _mk_user(db, "blocked", status="blocked", email="boss@example.com")

    again = auth.upsert_user(db, "github", f"{PREFIX}blocked", "boss@example.com", "Boss",
                             email_verified=True)

    assert again.status == "blocked"


# ── Basic-auth checks ───────────────────────────────────────────────────────
def test_admin_ui_rejects_wrong_basic_password(client):
    r = client.get("/admin", auth=(get_settings().admin_user, get_settings().admin_password + "-wrong"))
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == 'Basic realm="notify-proxy admin"'


def test_check_basic_rejects_wrong_username():
    with pytest.raises(HTTPException) as e:
        auth._check_basic(_basic(user=get_settings().admin_user + "x"))
    assert e.value.status_code == 401


def test_check_basic_rejects_everything_without_configured_password(override_settings):
    # Even the "matching" empty password must not open the admin UI.
    override_settings(admin_password="")
    with pytest.raises(HTTPException) as e:
        auth._check_basic(_basic(password=""))
    assert e.value.status_code == 401


# ── require_login / require_user / require_admin ────────────────────────────
def test_require_login_basic_mode_returns_transient_admin(override_settings, db):
    override_settings(oauth_enabled_providers=())
    u = auth.require_login(_req(), db, _basic())
    assert u.provider == "basic" and u.is_admin and u.is_approved and u.id is None


def test_require_login_basic_mode_rejects_missing_credentials(override_settings, db):
    override_settings(oauth_enabled_providers=())
    with pytest.raises(HTTPException) as e:
        auth.require_login(_req(), db, None)
    assert e.value.status_code == 401


def test_require_login_oauth_without_session_redirects_to_login(oauth_on, db):
    with pytest.raises(HTTPException) as e:
        auth.require_login(_req(), db, None)
    assert e.value.status_code == 303 and e.value.headers["Location"] == "/login"


def test_require_login_oauth_admits_pending_user(oauth_on, db):
    u = _mk_user(db, "login-pending", status="pending")
    assert auth.require_login(_req({"uid": u.id}), db, None).id == u.id


def test_require_login_oauth_stale_session_redirects_to_login(oauth_on, db):
    # uid of a deleted account: treated like no session.
    with pytest.raises(HTTPException) as e:
        auth.require_login(_req({"uid": 987654321}), db, None)
    assert e.value.headers["Location"] == "/login"


def test_require_user_returns_approved_user(oauth_on, db):
    u = _mk_user(db, "approved")
    assert auth.require_user(_req({"uid": u.id}), db, None).id == u.id


def test_require_admin_without_session_redirects_to_login(oauth_on, db):
    with pytest.raises(HTTPException) as e:
        auth.require_admin(_req(), db, None)
    assert e.value.status_code == 303 and e.value.headers["Location"] == "/login"


# ── /pending ────────────────────────────────────────────────────────────────
def test_pending_page_redirects_approved_principal_to_admin(client):
    # Basic mode: the Basic operator is an approved admin.
    r = client.get("/pending", auth=(get_settings().admin_user, get_settings().admin_password), follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/admin"


def test_pending_page_renders_for_pending_user(client):
    pending = User(provider="github", provider_sub=f"{PREFIX}p", email="wait@example.com",
                   name="Waiting Wanda", role="user", status="pending")
    app.dependency_overrides[auth.require_login] = lambda: pending
    try:
        r = client.get("/pending", follow_redirects=False)
    finally:
        app.dependency_overrides.pop(auth.require_login, None)
    assert r.status_code == 200
    assert "Awaiting approval" in r.text
    assert "Waiting Wanda" in r.text and "wait@example.com" in r.text


# ── /auth/{provider}/login ──────────────────────────────────────────────────
def test_oauth_login_404_when_oauth_disabled(override_settings, client):
    override_settings(oauth_enabled_providers=())
    assert client.get("/auth/github/login", follow_redirects=False).status_code == 404


def test_oauth_login_404_for_unknown_provider(oauth_on, monkeypatch, client):
    monkeypatch.setattr(auth.oauth, "create_client", lambda provider: None)
    r = client.get("/auth/nope/login", follow_redirects=False)
    assert r.status_code == 404 and r.json()["detail"] == "unknown provider"


def test_oauth_login_uses_base_url_for_callback(oauth_on, monkeypatch, client, override_settings):
    fake = _FakeOAuthClient()
    monkeypatch.setattr(auth.oauth, "create_client", lambda provider: fake)
    override_settings(base_url="https://notify.example.test")

    r = client.get("/auth/github/login", follow_redirects=False)

    assert fake.redirect_uris == ["https://notify.example.test/auth/github/callback"]
    assert r.status_code == 302 and r.headers["location"].startswith("https://provider.example/authorize")


def test_oauth_login_derives_callback_from_request_without_base_url(oauth_on, monkeypatch, client, override_settings):
    fake = _FakeOAuthClient()
    monkeypatch.setattr(auth.oauth, "create_client", lambda provider: fake)
    override_settings(base_url="")

    r = client.get("/auth/microsoft/login", follow_redirects=False)

    assert fake.redirect_uris == ["http://testserver/auth/microsoft/callback"]
    assert r.status_code == 302


# ── /auth/{provider}/callback edge cases ────────────────────────────────────
def test_callback_provider_without_userinfo_mapping_is_rejected(oauth_on, monkeypatch, db):
    # A registered client for a provider the callback has no profile mapping
    # for yields no subject -> no account is created.
    monkeypatch.setattr(auth.oauth, "create_client", lambda provider: _FakeOAuthClient(token={"t": 1}))
    req = _req()
    before = db.query(User).count()

    resp = asyncio.run(auth_routes.oauth_callback("gitlab", req, db))

    assert resp.status_code == 303 and resp.headers["location"] == "/login?error=userinfo"
    assert db.query(User).count() == before and "uid" not in req.session


def test_callback_userinfo_fetch_error_redirects_and_logs(oauth_on, monkeypatch, db, caplog):
    fake = _FakeOAuthClient(token={"access_token": "t"}, get_error=RuntimeError("github down"))
    monkeypatch.setattr(auth.oauth, "create_client", lambda provider: fake)
    req = _req()
    before = db.query(User).count()

    with caplog.at_level(logging.WARNING, logger="app.routes.auth"):
        resp = asyncio.run(auth_routes.oauth_callback("github", req, db))

    assert resp.headers["location"] == "/login?error=userinfo"
    assert db.query(User).count() == before and "uid" not in req.session
    assert any("oauth userinfo failed for github" in r.getMessage() for r in caplog.records)


def test_callback_microsoft_userinfo_endpoint_and_preferred_username(oauth_on, monkeypatch, db, override_settings):
    # No id_token claims in the token -> the userinfo endpoint is queried. The
    # preferred_username fallback fills the email but must never satisfy the
    # (privileged) admin allowlist.
    override_settings(oauth_admin_emails=frozenset({"boss@corp.example.com"}))
    fake = _FakeOAuthClient(
        token={"access_token": "t"},
        userinfo={"sub": f"{PREFIX}ms", "name": "Boss?", "preferred_username": "boss@corp.example.com",
                  "email_verified": True},
    )
    monkeypatch.setattr(auth.oauth, "create_client", lambda provider: fake)
    req = _req()

    resp = asyncio.run(auth_routes.oauth_callback("microsoft", req, db))

    assert fake.userinfo_calls == 1
    assert resp.headers["location"] == "/pending"
    u = db.query(User).filter(User.provider_sub == f"{PREFIX}ms").one()
    assert u.email == "boss@corp.example.com"
    assert u.role == "user" and u.status == "pending"
    assert req.session["uid"] == u.id


# ── User management pages ───────────────────────────────────────────────────
@pytest.fixture
def acting_admin(db):
    admin = _mk_user(db, "admin", role="admin", name="Ada Admin")
    app.dependency_overrides[auth.require_admin] = lambda: admin
    try:
        yield admin
    finally:
        app.dependency_overrides.pop(auth.require_admin, None)


def test_users_list_shows_all_users(acting_admin, db, client):
    _mk_user(db, "listed", status="pending", name="Pending Pete")
    r = client.get("/admin/users")
    assert r.status_code == 200
    assert "Ada Admin" in r.text and "Pending Pete" in r.text


def test_user_action_on_unknown_id_is_404(acting_admin, db, client):
    for action in ("approve", "block", "promote", "demote", "delete"):
        assert client.post(f"/admin/users/987654321/{action}").status_code == 404


def test_user_delete_removes_account(acting_admin, db, client):
    victim = _mk_user(db, "victim")
    victim_id = victim.id

    r = client.post(f"/admin/users/{victim_id}/delete", follow_redirects=False)

    assert r.status_code == 303 and r.headers["location"] == "/admin/users"
    db.expire_all()
    assert db.get(User, victim_id) is None
    assert db.get(User, acting_admin.id) is not None


def test_users_page_basic_mode_requires_admin_credentials(db, client):
    assert client.get("/admin/users").status_code == 401
    r = client.get("/admin/users", auth=(get_settings().admin_user, get_settings().admin_password))
    assert r.status_code == 200
