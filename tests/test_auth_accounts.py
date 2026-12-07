"""Accounts and access: existing-account updates, Basic auth, the login guards,
the pending page and user management.

The suite imports the app in Basic mode. OAuth mode is switched on per test by
overriding ``oauth_enabled_providers`` in the settings (``oauth_enabled()`` reads
them at call time), as tests/test_oauth_flow.py does. The guards read
``request.session``, which only exists in OAuth mode, so they are called directly
with a fake request; everything else is driven through TestClient. Provider
registration from the environment is covered at boot in tests/test_startup.py,
the OAuth login and callback routes in tests/test_oauth_flow.py.
"""
import types

import pytest
from fastapi import HTTPException
from fastapi.security import HTTPBasicCredentials
from fastapi.testclient import TestClient

from app import auth
from app.config import get_settings
from app.database import SessionLocal, get_db
from app.main import app
from app.models import User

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
    # No peer, headers or matched route (read by security_log.log_event).
    return types.SimpleNamespace(session=session if session is not None else {},
                                 client=None, headers={}, scope={})


def _basic(user=None, password=None) -> HTTPBasicCredentials:
    return HTTPBasicCredentials(
        username=get_settings().admin_user if user is None else user,
        password=get_settings().admin_password if password is None else password,
    )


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


def test_admin_ui_rejects_wrong_basic_username(client):
    settings = get_settings()
    r = client.get("/admin", auth=(settings.admin_user + "x", settings.admin_password))
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == 'Basic realm="notify-proxy admin"'


def test_admin_ui_rejects_everything_without_configured_password(override_settings, client):
    # Even the "matching" empty password must not open the admin UI.
    override_settings(admin_password="")
    assert client.get("/admin", auth=(get_settings().admin_user, "")).status_code == 401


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


def test_users_page_shows_the_admin_navigation(db, client):
    r = client.get("/admin/users", auth=(get_settings().admin_user, get_settings().admin_password))
    for href in ("/admin/settings", "/admin/users", "/admin/audit", "/admin/projects/new"):
        assert f'href="{href}"' in r.text
