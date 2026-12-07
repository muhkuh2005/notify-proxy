"""OAuth login/callback logic in app/routes/auth.py.

The app only mounts Starlette's SessionMiddleware when OAuth is enabled *at
import time*. Under the test suite the app is imported in BASIC mode, so the
callback cannot be driven through a TestClient session. Instead we invoke the
route coroutines directly with a fake request object whose ``.session`` is a
plain dict, drive ``asyncio.run`` for the async routes, and monkeypatch
``auth.oauth.create_client`` to return a fake OAuth client. ``/auth/<p>/login``
needs no session, so those tests go through TestClient. A full login against
real Authlib clients runs at boot in tests/test_startup.py.

Run on its own (conftest gives every session a unique temp database)::

    .venv/bin/python -m pytest tests/test_oauth_flow.py -q
"""
import asyncio
import logging
import types

import pytest
from fastapi.responses import RedirectResponse
from fastapi.testclient import TestClient

# Importing app.main migrates the (unique) db to the newest schema.
import app.main  # noqa: F401  (side effect: create tables)
from app import auth
from app.database import SessionLocal
from app.models import User
from app.routes import auth as auth_routes


# ── Fakes ────────────────────────────────────────────────────────────────────
class _FakeResp:
    """Mimics an httpx-style response with a ``.json()`` method."""

    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


class _FakeClient:
    """Stand-in for an authlib OAuth client.

    ``token`` is the dict returned by ``authorize_access_token``. ``responses``
    maps a request path (e.g. ``"user"``) to the payload returned by ``.get``.
    Set ``raise_token`` to simulate an ``authorize_access_token`` failure and
    ``get_error`` to make every ``.get`` raise. ``redirect_uris`` records the
    callback URLs ``authorize_redirect`` was asked to use.
    """

    def __init__(self, token=None, responses=None, raise_token=False, userinfo=None, get_error=None):
        self._token = token if token is not None else {}
        self._responses = responses or {}
        self._raise_token = raise_token
        self._userinfo = userinfo
        self._get_error = get_error
        self.calls = []  # record of get() paths, for assertions
        self.redirect_uris = []

    async def authorize_redirect(self, request, redirect_uri):
        self.redirect_uris.append(str(redirect_uri))
        return RedirectResponse(url=f"https://provider.example/authorize?redirect_uri={redirect_uri}",
                                status_code=302)

    async def userinfo(self, token=None):
        self.calls.append("userinfo")
        return self._userinfo or {}

    async def authorize_access_token(self, request):
        if self._raise_token:
            raise RuntimeError("boom: state mismatch")
        return self._token

    async def get(self, path, token=None):
        self.calls.append(path)
        if self._get_error:
            raise self._get_error
        if path not in self._responses:
            raise KeyError(f"unexpected get path: {path}")
        return _FakeResp(self._responses[path])


def _fake_request():
    """A minimal request whose ``.session`` is a plain mutable dict; no peer,
    headers or matched route (read by `security_log.log_event`)."""
    return types.SimpleNamespace(session={}, client=None, headers={}, scope={})


def _patch_client(monkeypatch, client):
    """Force ``auth.oauth.create_client`` to yield ``client`` for any provider."""
    monkeypatch.setattr(auth.oauth, "create_client", lambda provider: client)


def _enable_oauth(override_settings, providers=("github", "microsoft")):
    override_settings(oauth_enabled_providers=tuple(providers))


# ── Fixtures ─────────────────────────────────────────────────────────────────
@pytest.fixture
def db():
    """A session whose User table is emptied before and after each test."""
    s = SessionLocal()
    s.query(User).delete()
    s.commit()
    try:
        yield s
    finally:
        s.query(User).delete()
        s.commit()
        s.close()


# ── _primary_email ───────────────────────────────────────────────────────────
def test_primary_email_prefers_primary_verified():
    emails = [
        {"email": "secondary@example.com", "primary": False, "verified": True},
        {"email": "main@example.com", "primary": True, "verified": True},
    ]
    assert auth_routes._primary_email(emails) == ("main@example.com", True)


def test_primary_email_falls_back_to_any_verified():
    emails = [
        {"email": "unverified@example.com", "primary": True, "verified": False},
        {"email": "verified@example.com", "primary": False, "verified": True},
    ]
    assert auth_routes._primary_email(emails) == ("verified@example.com", True)


def test_primary_email_unverified_when_none_verified():
    emails = [
        {"email": "only@example.com", "primary": True, "verified": False},
    ]
    assert auth_routes._primary_email(emails) == ("only@example.com", False)


def test_primary_email_empty_list():
    assert auth_routes._primary_email([]) == (None, False)


# ── oauth_callback: github ───────────────────────────────────────────────────
def test_callback_github_first_user_becomes_admin(monkeypatch, db, override_settings):
    # No admin-email allowlist -> the first-ever user is bootstrapped to admin.
    override_settings(oauth_admin_emails=frozenset())
    _enable_oauth(override_settings)
    client = _FakeClient(
        token={"access_token": "t"},
        responses={"user": {"id": 4242, "login": "octocat", "name": "Octo Cat",
                            "email": "octo@example.com"}},
    )
    _patch_client(monkeypatch, client)

    req = _fake_request()
    resp = asyncio.run(auth_routes.oauth_callback("github", req, db))

    assert resp.status_code == 303
    assert resp.headers["location"] == "/admin"  # admin -> straight to /admin
    user = db.query(User).filter(User.provider == "github", User.provider_sub == "4242").first()
    assert user is not None
    assert user.role == "admin" and user.status == "approved"
    assert req.session["uid"] == user.id
    # Public profile email present -> the /user/emails endpoint is never hit.
    assert client.calls == ["user"]


def test_callback_github_second_user_is_pending(monkeypatch, db, override_settings):
    override_settings(oauth_admin_emails=frozenset())
    _enable_oauth(override_settings)

    # Seed an existing (first) user so the new login is NOT the first-ever.
    db.add(User(provider="github", provider_sub="1", email="first@example.com",
                name="First", role="admin", status="approved"))
    db.commit()

    client = _FakeClient(
        token={"access_token": "t"},
        responses={"user": {"id": 999, "login": "newbie", "name": "New Bie",
                            "email": "new@example.com"}},
    )
    _patch_client(monkeypatch, client)

    req = _fake_request()
    resp = asyncio.run(auth_routes.oauth_callback("github", req, db))

    assert resp.status_code == 303
    assert resp.headers["location"] == "/pending"
    user = db.query(User).filter(User.provider_sub == "999").first()
    assert user.role == "user" and user.status == "pending"
    assert req.session["uid"] == user.id


def test_callback_github_no_profile_email_uses_emails_endpoint(monkeypatch, db, override_settings):
    override_settings(oauth_admin_emails=frozenset())
    _enable_oauth(override_settings)
    client = _FakeClient(
        token={"access_token": "t"},
        responses={
            "user": {"id": 7, "login": "noemail", "name": "No Email", "email": None},
            "user/emails": [
                {"email": "fallback@example.com", "primary": True, "verified": True},
            ],
        },
    )
    _patch_client(monkeypatch, client)

    req = _fake_request()
    resp = asyncio.run(auth_routes.oauth_callback("github", req, db))

    assert resp.status_code == 303
    user = db.query(User).filter(User.provider_sub == "7").first()
    assert user.email == "fallback@example.com"
    # Both endpoints were consulted because the profile carried no email.
    assert client.calls == ["user", "user/emails"]


def test_callback_blocked_user_clears_session(monkeypatch, db, override_settings):
    override_settings(oauth_admin_emails=frozenset())
    _enable_oauth(override_settings)

    # Pre-create a blocked user for this provider+sub.
    db.add(User(provider="github", provider_sub="55", email="blk@example.com",
                name="Blocked", role="user", status="blocked"))
    db.commit()

    client = _FakeClient(
        token={"access_token": "t"},
        responses={"user": {"id": 55, "login": "blk", "name": "Blocked",
                            "email": "blk@example.com"}},
    )
    _patch_client(monkeypatch, client)

    req = _fake_request()
    req.session["stale"] = "value"  # ensure clear() actually wipes pre-existing data
    resp = asyncio.run(auth_routes.oauth_callback("github", req, db))

    assert resp.status_code == 303
    assert resp.headers["location"] == "/login?error=blocked"
    assert req.session == {}  # session cleared, no uid set


def test_callback_token_failure_redirects_to_login_error_auth(monkeypatch, db, override_settings):
    _enable_oauth(override_settings)
    client = _FakeClient(raise_token=True)
    _patch_client(monkeypatch, client)

    req = _fake_request()
    resp = asyncio.run(auth_routes.oauth_callback("github", req, db))

    assert resp.status_code == 303
    assert resp.headers["location"] == "/login?error=auth"
    assert "uid" not in req.session


def test_callback_missing_sub_redirects_to_userinfo_error(monkeypatch, db, override_settings):
    _enable_oauth(override_settings)
    # Profile carries no id -> sub is falsy -> userinfo error branch.
    client = _FakeClient(
        token={"access_token": "t"},
        responses={"user": {"login": "noid", "name": "No Id", "email": "x@example.com"}},
    )
    _patch_client(monkeypatch, client)

    req = _fake_request()
    resp = asyncio.run(auth_routes.oauth_callback("github", req, db))

    assert resp.status_code == 303
    assert resp.headers["location"] == "/login?error=userinfo"
    assert "uid" not in req.session


def test_callback_unknown_provider_404(monkeypatch, db, override_settings):
    from fastapi import HTTPException

    _enable_oauth(override_settings)
    # create_client returns None for an unregistered/unknown provider.
    monkeypatch.setattr(auth.oauth, "create_client", lambda provider: None)

    req = _fake_request()
    with pytest.raises(HTTPException) as ei:
        asyncio.run(auth_routes.oauth_callback("nope", req, db))
    assert ei.value.status_code == 404


def test_callback_disabled_oauth_404(override_settings, db):
    from fastapi import HTTPException

    override_settings(oauth_enabled_providers=())  # oauth_enabled() -> False
    req = _fake_request()
    with pytest.raises(HTTPException) as ei:
        asyncio.run(auth_routes.oauth_callback("github", req, db))
    assert ei.value.status_code == 404


# ── oauth_callback: microsoft ────────────────────────────────────────────────
def test_callback_microsoft_creates_user_from_token_userinfo(monkeypatch, db, override_settings):
    override_settings(oauth_admin_emails=frozenset())
    _enable_oauth(override_settings)
    # Microsoft puts the OIDC claims under token["userinfo"]; no .get() call needed.
    client = _FakeClient(
        token={
            "access_token": "t",
            "userinfo": {
                "sub": "ms-sub-123",
                "email": "user@corp.example.com",
                "email_verified": True,
                "name": "Corp User",
            },
        },
    )
    _patch_client(monkeypatch, client)

    req = _fake_request()
    resp = asyncio.run(auth_routes.oauth_callback("microsoft", req, db))

    assert resp.status_code == 303
    user = db.query(User).filter(User.provider == "microsoft",
                                 User.provider_sub == "ms-sub-123").first()
    assert user is not None
    assert user.email == "user@corp.example.com"
    assert user.name == "Corp User"
    assert req.session["uid"] == user.id
    # token already carried userinfo -> no HTTP fetch performed.
    assert client.calls == []


def test_callback_microsoft_admin_email_grants_admin(monkeypatch, db, override_settings):
    # A provider-verified email on the allowlist bootstraps an admin even though
    # other users may already exist.
    override_settings(oauth_admin_emails=frozenset({"boss@corp.example.com"}))
    _enable_oauth(override_settings)
    db.add(User(provider="github", provider_sub="1", email="someone@example.com",
                name="Someone", role="user", status="approved"))
    db.commit()

    client = _FakeClient(
        token={
            "userinfo": {
                "sub": "ms-boss",
                "email": "boss@corp.example.com",
                "email_verified": True,
                "name": "The Boss",
            },
        },
    )
    _patch_client(monkeypatch, client)

    req = _fake_request()
    resp = asyncio.run(auth_routes.oauth_callback("microsoft", req, db))

    assert resp.headers["location"] == "/admin"
    user = db.query(User).filter(User.provider_sub == "ms-boss").first()
    assert user.role == "admin" and user.status == "approved"


# ── oauth_callback: error paths ──────────────────────────────────────────────
def test_callback_oidc_userinfo_without_subject_is_rejected(monkeypatch, db, override_settings):
    # Neither the token nor the userinfo endpoint names a subject -> no account.
    _enable_oauth(override_settings, providers=("gitlab",))
    _patch_client(monkeypatch, _FakeClient(token={"t": 1}))
    req = _fake_request()

    resp = asyncio.run(auth_routes.oauth_callback("gitlab", req, db))

    assert resp.status_code == 303 and resp.headers["location"] == "/login?error=userinfo"
    assert db.query(User).count() == 0 and "uid" not in req.session


def test_callback_userinfo_fetch_error_redirects_and_logs(monkeypatch, db, caplog, override_settings):
    _enable_oauth(override_settings)
    _patch_client(monkeypatch, _FakeClient(token={"access_token": "t"},
                                           get_error=RuntimeError("github down")))
    req = _fake_request()

    with caplog.at_level(logging.WARNING, logger="app.routes.auth"):
        resp = asyncio.run(auth_routes.oauth_callback("github", req, db))

    assert resp.headers["location"] == "/login?error=userinfo"
    assert db.query(User).count() == 0 and "uid" not in req.session
    assert any("oauth userinfo failed for github" in r.getMessage() for r in caplog.records)


def test_callback_microsoft_userinfo_endpoint_and_preferred_username(monkeypatch, db, override_settings):
    # No id_token claims in the token -> the userinfo endpoint is queried. The
    # preferred_username fallback fills the email but must never satisfy the
    # (privileged) admin allowlist.
    override_settings(oauth_admin_emails=frozenset({"boss@corp.example.com"}))
    _enable_oauth(override_settings)
    client = _FakeClient(
        token={"access_token": "t"},
        userinfo={"sub": "ms-pref", "name": "Boss?", "preferred_username": "boss@corp.example.com",
                  "email_verified": True},
    )
    _patch_client(monkeypatch, client)
    req = _fake_request()

    resp = asyncio.run(auth_routes.oauth_callback("microsoft", req, db))

    assert client.calls == ["userinfo"]
    assert resp.headers["location"] == "/pending"
    u = db.query(User).filter(User.provider_sub == "ms-pref").one()
    assert u.email == "boss@corp.example.com"
    assert u.role == "user" and u.status == "pending"
    assert req.session["uid"] == u.id


# ── /auth/{provider}/login ───────────────────────────────────────────────────
def test_oauth_login_404_when_oauth_disabled(override_settings):
    override_settings(oauth_enabled_providers=())
    assert TestClient(app.main.app).get("/auth/github/login", follow_redirects=False).status_code == 404


def test_oauth_login_404_for_unknown_provider(override_settings):
    _enable_oauth(override_settings)
    r = TestClient(app.main.app).get("/auth/nope/login", follow_redirects=False)
    assert r.status_code == 404 and r.json()["detail"] == "unknown provider"


def test_oauth_login_uses_base_url_for_callback(monkeypatch, override_settings):
    _enable_oauth(override_settings)
    client = _FakeClient()
    _patch_client(monkeypatch, client)
    override_settings(base_url="https://notify.example.test")

    r = TestClient(app.main.app).get("/auth/github/login", follow_redirects=False)

    assert client.redirect_uris == ["https://notify.example.test/auth/github/callback"]
    assert r.status_code == 302 and r.headers["location"].startswith("https://provider.example/authorize")


def test_oauth_login_derives_callback_from_request_without_base_url(monkeypatch, override_settings):
    _enable_oauth(override_settings)
    client = _FakeClient()
    _patch_client(monkeypatch, client)
    override_settings(base_url="")

    r = TestClient(app.main.app).get("/auth/microsoft/login", follow_redirects=False)

    assert client.redirect_uris == ["http://testserver/auth/microsoft/callback"]
    assert r.status_code == 302


# ── login_page / logout ──────────────────────────────────────────────────────
def test_login_page_redirects_to_admin_when_oauth_disabled(override_settings):
    override_settings(oauth_enabled_providers=())  # oauth_enabled() -> False
    req = _fake_request()
    resp = auth_routes.login_page(req)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/admin"


def test_login_page_renders_providers_when_oauth_enabled(monkeypatch, override_settings):
    from starlette.requests import Request

    _enable_oauth(override_settings)
    # available_providers() filters by registered credentials; force a known list
    # so we don't depend on env-registered OAuth clients.
    monkeypatch.setattr(auth, "available_providers", lambda: ["github", "microsoft"])

    # A real Starlette Request is needed because the template renderer reads
    # request scope; build a minimal ASGI scope.
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/login",
        "headers": [],
        "query_string": b"",
        "app": app.main.app,
    }
    request = Request(scope)
    resp = auth_routes.login_page(request)

    assert resp.status_code == 200
    body = resp.body.decode()
    assert "github" in body
    assert "microsoft" in body


def test_logout_clears_session_and_redirects(override_settings):
    _enable_oauth(override_settings)
    req = _fake_request()
    req.session["uid"] = 123
    resp = auth_routes.logout(req)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/login"
    assert req.session == {}  # cleared


def test_logout_basic_mode_does_not_touch_session(override_settings):
    # In basic mode the request has no usable session; logout must not call
    # .clear() (oauth_enabled() is False) and should still redirect to /login.
    override_settings(oauth_enabled_providers=())
    req = types.SimpleNamespace()  # deliberately *no* .session attribute
    resp = auth_routes.logout(req)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/login"


# ── oauth_callback: GitLab and generic OIDC ─────────────────────────────────
def _with_trust_email(monkeypatch, provider, trust):
    monkeypatch.setattr(auth, "PROVIDERS", {provider: auth.ProviderConfig(
        name=provider, label=provider, kind="oidc", register_kwargs={}, trust_email=trust)})


def test_callback_gitlab_creates_user_from_id_token_claims(monkeypatch, db, override_settings):
    override_settings(oauth_admin_emails=frozenset())
    _enable_oauth(override_settings, providers=("gitlab",))
    client = _FakeClient(token={"userinfo": {
        "sub": "42", "nickname": "jdoe", "email": "j@example.com", "email_verified": True}})
    _patch_client(monkeypatch, client)

    req = _fake_request()
    resp = asyncio.run(auth_routes.oauth_callback("gitlab", req, db))

    assert resp.status_code == 303
    user = db.query(User).filter(User.provider == "gitlab", User.provider_sub == "42").first()
    assert user.name == "jdoe"  # no `name` claim -> nickname
    assert user.email == "j@example.com"
    assert client.calls == []


def test_callback_generic_oidc_falls_back_to_userinfo_endpoint(monkeypatch, db, override_settings):
    override_settings(oauth_admin_emails=frozenset())
    _enable_oauth(override_settings, providers=("authentik",))
    client = _FakeClient(token={"access_token": "t"}, userinfo={
        "sub": "ak-1", "preferred_username": "alice", "email": "alice@example.com"})
    _patch_client(monkeypatch, client)

    req = _fake_request()
    asyncio.run(auth_routes.oauth_callback("authentik", req, db))

    user = db.query(User).filter(User.provider == "authentik").first()
    assert user.provider_sub == "ak-1" and user.name == "alice"
    assert client.calls == ["userinfo"]


def test_callback_generic_oidc_unverified_email_never_grants_admin(monkeypatch, db, override_settings):
    override_settings(oauth_admin_emails=frozenset({"alice@example.com"}))
    _enable_oauth(override_settings, providers=("authentik",))
    _with_trust_email(monkeypatch, "authentik", False)
    client = _FakeClient(token={"userinfo": {
        "sub": "ak-1", "email": "alice@example.com", "email_verified": False}})
    _patch_client(monkeypatch, client)

    resp = asyncio.run(auth_routes.oauth_callback("authentik", _fake_request(), db))

    assert resp.headers["location"] == "/pending"
    user = db.query(User).filter(User.provider == "authentik").first()
    assert user.role == "user" and user.status == "pending"


def test_callback_generic_oidc_trust_email_opt_in_grants_admin(monkeypatch, db, override_settings):
    override_settings(oauth_admin_emails=frozenset({"alice@example.com"}))
    _enable_oauth(override_settings, providers=("authentik",))
    _with_trust_email(monkeypatch, "authentik", True)
    client = _FakeClient(token={"userinfo": {"sub": "ak-1", "email": "alice@example.com"}})
    _patch_client(monkeypatch, client)

    resp = asyncio.run(auth_routes.oauth_callback("authentik", _fake_request(), db))

    assert resp.headers["location"] == "/admin"


def test_callback_non_microsoft_ignores_preferred_username_as_email(monkeypatch, db, override_settings):
    override_settings(oauth_admin_emails=frozenset())
    _enable_oauth(override_settings, providers=("gitlab",))
    client = _FakeClient(token={"userinfo": {"sub": "7", "preferred_username": "jdoe"}})
    _patch_client(monkeypatch, client)

    asyncio.run(auth_routes.oauth_callback("gitlab", _fake_request(), db))

    user = db.query(User).filter(User.provider == "gitlab").first()
    assert user.email is None and user.name == "jdoe"


def test_callback_fetches_email_from_userinfo_when_id_token_lacks_it(monkeypatch, db, override_settings):
    override_settings(oauth_admin_emails=frozenset({"j@example.com"}))
    _enable_oauth(override_settings, providers=("gitlab",))
    _with_trust_email(monkeypatch, "gitlab", False)
    client = _FakeClient(token={"userinfo": {"sub": "42", "name": "J"}},
                         userinfo={"sub": "42", "email": "j@example.com", "email_verified": True})
    _patch_client(monkeypatch, client)

    resp = asyncio.run(auth_routes.oauth_callback("gitlab", _fake_request(), db))

    assert client.calls == ["userinfo"]
    assert resp.headers["location"] == "/admin"
    user = db.query(User).filter(User.provider == "gitlab").first()
    assert user.email == "j@example.com"


def test_callback_ignores_userinfo_email_of_another_subject(monkeypatch, db, override_settings):
    override_settings(oauth_admin_emails=frozenset({"boss@example.com"}))
    _enable_oauth(override_settings, providers=("gitlab",))
    db.add(User(provider="github", provider_sub="1", role="admin", status="approved"))
    db.commit()
    client = _FakeClient(token={"userinfo": {"sub": "42"}},
                         userinfo={"sub": "99", "email": "boss@example.com", "email_verified": True})
    _patch_client(monkeypatch, client)

    asyncio.run(auth_routes.oauth_callback("gitlab", _fake_request(), db))

    user = db.query(User).filter(User.provider == "gitlab").first()
    assert user.email is None and user.role == "user"


def test_callback_microsoft_without_email_shows_preferred_username_unverified(monkeypatch, db, override_settings):
    override_settings(oauth_admin_emails=frozenset({"boss@corp.example.com"}))
    _enable_oauth(override_settings, providers=("microsoft",))
    db.add(User(provider="github", provider_sub="1", role="admin", status="approved"))
    db.commit()
    client = _FakeClient(token={"userinfo": {"sub": "ms-1", "preferred_username": "boss@corp.example.com"}})
    _patch_client(monkeypatch, client)

    asyncio.run(auth_routes.oauth_callback("microsoft", _fake_request(), db))

    user = db.query(User).filter(User.provider == "microsoft").first()
    assert user.email == "boss@corp.example.com"
    assert user.role == "user"  # preferred_username never grants admin


def test_callback_keeps_id_token_claims_when_userinfo_fetch_fails(monkeypatch, db, override_settings):
    override_settings(oauth_admin_emails=frozenset())
    _enable_oauth(override_settings, providers=("microsoft",))

    class _Failing(_FakeClient):
        async def userinfo(self, token=None):
            raise RuntimeError("userinfo endpoint down")

    client = _Failing(token={"userinfo": {"sub": "ms-2", "name": "Ms User",
                                          "preferred_username": "ms@corp.example.com"}})
    _patch_client(monkeypatch, client)

    asyncio.run(auth_routes.oauth_callback("microsoft", _fake_request(), db))

    user = db.query(User).filter(User.provider == "microsoft").first()
    assert user.name == "Ms User" and user.email == "ms@corp.example.com"


# ── oauth_callback: partial GitHub profiles ─────────────────────────────────
def _with_existing_admin(db):
    """Keep the first-user-becomes-admin rule out of the way."""
    db.add(User(provider="github", provider_sub="1", role="admin", status="approved"))
    db.commit()


def test_callback_github_name_falls_back_to_login(monkeypatch, db, override_settings):
    override_settings(oauth_admin_emails=frozenset())
    _enable_oauth(override_settings)
    _with_existing_admin(db)
    client = _FakeClient(token={"access_token": "t"},
                         responses={"user": {"id": 8, "login": "octo", "email": "o@example.com"}})
    _patch_client(monkeypatch, client)

    asyncio.run(auth_routes.oauth_callback("github", _fake_request(), db))

    user = db.query(User).filter(User.provider_sub == "8").one()
    assert user.name == "octo" and user.email == "o@example.com"


def test_callback_github_non_list_emails_response_logs_in_without_email(monkeypatch, db, override_settings):
    override_settings(oauth_admin_emails=frozenset())
    _enable_oauth(override_settings)
    _with_existing_admin(db)
    client = _FakeClient(token={"access_token": "t"}, responses={
        "user": {"id": 9, "login": "nomail", "email": None},
        "user/emails": {"message": "Resource not accessible by integration"},
    })
    _patch_client(monkeypatch, client)

    req = _fake_request()
    resp = asyncio.run(auth_routes.oauth_callback("github", req, db))

    assert resp.headers["location"] == "/pending"
    user = db.query(User).filter(User.provider_sub == "9").one()
    assert user.email is None and req.session["uid"] == user.id


def test_callback_github_emails_endpoint_failure_keeps_profile_and_logs_in(monkeypatch, db, caplog, override_settings):
    # The profile already yielded a subject when /user/emails fails: the
    # login goes through with the fields read so far and no email.
    override_settings(oauth_admin_emails=frozenset())
    _enable_oauth(override_settings)
    _with_existing_admin(db)
    client = _FakeClient(token={"access_token": "t"},
                         responses={"user": {"id": 10, "login": "half", "name": "Half", "email": None}})
    _patch_client(monkeypatch, client)

    req = _fake_request()
    with caplog.at_level("WARNING", logger="app.routes.auth"):
        resp = asyncio.run(auth_routes.oauth_callback("github", req, db))

    assert client.calls == ["user", "user/emails"]
    assert resp.headers["location"] == "/pending"
    user = db.query(User).filter(User.provider_sub == "10").one()
    assert user.name == "Half" and user.email is None
    assert req.session["uid"] == user.id
    assert any("oauth userinfo failed for github" in r.getMessage() for r in caplog.records)
