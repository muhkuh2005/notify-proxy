"""Cross-site request rejection in every auth mode (v5.0.0-3.5.1).

Browsers attach HTTP Basic credentials, the OAuth session cookie and the
proxy's login cookie to cross-site form posts alike. Every state-changing
request to an authenticated route must therefore come from this origin.
"""
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from app import auth
from app.database import SessionLocal
from app.main import app
from app.models import Project, User

BASIC = ("admin", "csrf-test-password")
INCOMING = "csrf-incoming-token"
CROSS_SITE = [
    {"sec-fetch-site": "cross-site"},
    {"sec-fetch-site": "same-site"},
    {"origin": "https://evil.example.com"},
    {"origin": "null"},
]
SAME_ORIGIN = [
    {"sec-fetch-site": "same-origin"},
    {"sec-fetch-site": "none"},  # typed into the address bar / bookmark
    {"origin": "http://testserver"},
    {},  # no browser metadata: not a browser, so no CSRF
]


@pytest.fixture
def client(override_settings):
    # Pin the values the requests below use, independent of the shell env.
    override_settings(admin_user=BASIC[0], admin_password=BASIC[1], coolify_incoming_token=INCOMING)
    return TestClient(app)


@pytest.fixture
def project():
    s = SessionLocal()
    try:
        s.query(Project).filter(Project.token == "csrf-target-token").delete()
        p = Project(name="csrf-target", token="csrf-target-token")
        s.add(p)
        s.commit()
        yield p.id
    finally:
        s.rollback()
        s.query(Project).filter(Project.token == "csrf-target-token").delete()
        s.commit()
        s.close()


def _project_exists(pid: int) -> bool:
    s = SessionLocal()
    try:
        return s.query(Project).filter(Project.id == pid).first() is not None
    finally:
        s.close()


# ── Basic mode (the default) ────────────────────────────────────────────────
@pytest.mark.parametrize("headers", CROSS_SITE)
def test_v5_0_0_3_5_1_basic_mode_rejects_cross_site_post(client, project, headers):
    r = client.post(f"/admin/projects/{project}/delete", auth=BASIC, headers=headers,
                    follow_redirects=False)
    assert r.status_code == 403
    assert _project_exists(project)


@pytest.mark.parametrize("headers", SAME_ORIGIN)
def test_v5_0_0_3_5_1_basic_mode_allows_same_origin_post(client, project, headers):
    r = client.post(f"/admin/projects/{project}/delete", auth=BASIC, headers=headers,
                    follow_redirects=False)
    assert r.status_code == 303
    assert not _project_exists(project)


def test_basic_mode_cross_site_get_is_allowed(client):
    r = client.get("/admin", auth=BASIC, headers={"sec-fetch-site": "cross-site"})
    assert r.status_code == 200


def test_basic_mode_cross_site_post_is_rejected_before_the_credential_check(client, project):
    # No 401 + WWW-Authenticate: a forged request must not open a login prompt.
    r = client.post(f"/admin/projects/{project}/delete", headers={"sec-fetch-site": "cross-site"})
    assert r.status_code == 403
    assert "www-authenticate" not in r.headers


# ── Routes that browsers do not call ────────────────────────────────────────
def test_webhook_post_with_cross_site_metadata_is_not_blocked(client):
    r = client.post(f"/webhook/coolify/{INCOMING}", json={},
                    headers={"sec-fetch-site": "cross-site", "origin": "https://evil.example.com"})
    assert r.status_code == 200
    assert r.json() == {"routed": False, "reason": "empty ping"}


def test_health_with_cross_site_metadata_is_not_blocked(client):
    assert client.get("/health", headers={"sec-fetch-site": "cross-site"}).status_code == 200


_GUARDS = {auth.require_login, auth.require_user, auth.require_admin}


def _guarded(dependant) -> bool:
    return any(d.call in _GUARDS or _guarded(d) for d in dependant.dependencies)


def test_every_state_changing_route_outside_webhook_is_guarded():
    """A new POST route without require_* would skip the cross-site check."""
    unguarded = [
        r.path for r in app.routes
        if isinstance(r, APIRoute)
        and r.methods - {"GET", "HEAD", "OPTIONS"}
        and not r.path.startswith("/webhook/")
        and not _guarded(r.dependant)
    ]
    assert unguarded == []


# ── OAuth mode ──────────────────────────────────────────────────────────────
@pytest.fixture
def oauth_admin(override_settings):
    override_settings(oauth_enabled_providers=("github",), proxy_auth_enabled=False)
    assert auth.oauth_enabled()
    s = SessionLocal()
    try:
        u = User(provider="github", provider_sub="csrf-admin", role="admin", status="approved")
        s.add(u)
        s.commit()
        yield s, u
    finally:
        s.rollback()
        s.query(User).filter(User.provider == "github", User.provider_sub == "csrf-admin").delete()
        s.commit()
        s.close()


def _oauth_req(uid: int, headers: dict, method: str = "POST"):
    return SimpleNamespace(method=method, session={"uid": uid},
                           headers={"host": "testserver", **headers})


@pytest.mark.parametrize("guard", [auth.require_login, auth.require_user, auth.require_admin])
@pytest.mark.parametrize("headers", CROSS_SITE)
def test_v5_0_0_3_5_1_oauth_mode_rejects_cross_site_post(oauth_admin, guard, headers):
    db, u = oauth_admin
    with pytest.raises(HTTPException) as ei:
        guard(_oauth_req(u.id, headers), db, None)
    assert ei.value.status_code == 403


@pytest.mark.parametrize("headers", SAME_ORIGIN)
def test_v5_0_0_3_5_1_oauth_mode_allows_same_origin_post(oauth_admin, headers):
    db, u = oauth_admin
    assert auth.require_admin(_oauth_req(u.id, headers), db, None).id == u.id


def test_oauth_mode_cross_site_get_is_allowed(oauth_admin):
    # Top-level navigations from the IdP (the callback) or from links are GETs.
    db, u = oauth_admin
    assert auth.require_admin(_oauth_req(u.id, {"sec-fetch-site": "cross-site"}, "GET"), db, None).id == u.id


# ── Reverse proxy that rewrites Host (plain HTTP: browsers send no Sec-Fetch-*) ─
def _behind_proxy(origin: str):
    return SimpleNamespace(method="POST", headers={"host": "app:8000", "origin": origin})


def test_origin_matching_base_url_is_same_origin_when_host_is_rewritten(override_settings):
    override_settings(base_url="http://Notify.LAN")
    auth.reject_cross_site(_behind_proxy("http://notify.lan"))


@pytest.mark.parametrize("base_url,origin", [
    ("", "http://notify.lan"),  # no BASE_URL: only Host counts
    ("http://notify.lan", "http://evil.lan"),
    ("http://notify.lan", "https://notify.lan"),  # another scheme is another origin
    ("http://notify.lan", "null"),
])
def test_origin_not_matching_host_or_base_url_is_cross_site(override_settings, base_url, origin):
    override_settings(base_url=base_url)
    with pytest.raises(HTTPException) as ei:
        auth.reject_cross_site(_behind_proxy(origin))
    assert ei.value.status_code == 403


@pytest.mark.parametrize("base_url,host,origin", [
    ("http://notify.lan:80", "app:8000", "http://notify.lan"),  # browsers drop default ports
    ("https://notify.lan:443/sub", "app:8000", "https://notify.lan"),
    ("", "notify.lan:80", "http://notify.lan"),
    ("", "notify.lan", "http://notify.lan:80"),
    ("", "Notify.LAN:8080", "http://notify.lan:8080"),
])
def test_default_ports_and_case_do_not_make_an_origin_foreign(override_settings, base_url, host, origin):
    override_settings(base_url=base_url)
    auth.reject_cross_site(SimpleNamespace(method="POST", headers={"host": host, "origin": origin}))


@pytest.mark.parametrize("host,origin", [
    ("notify.lan:8080", "http://notify.lan"),  # another port is another origin
    ("", "null"),  # an empty Host never matches
    ("", "file://"),
    ("notify.lan", "http://notify.lan:99999"),  # invalid port
])
def test_port_mismatch_or_empty_host_is_cross_site(override_settings, host, origin):
    override_settings(base_url="")
    with pytest.raises(HTTPException):
        auth.reject_cross_site(SimpleNamespace(method="POST", headers={"host": host, "origin": origin}))


def test_rejection_is_logged_with_the_values_that_decided_it(caplog, override_settings):
    override_settings(base_url="")
    with caplog.at_level("WARNING", logger="app.auth"), pytest.raises(HTTPException):
        auth.reject_cross_site(_behind_proxy("http://evil.lan"))
    (record,) = [r for r in caplog.records if r.name == "app.auth"]
    # (Sec-Fetch-Site, Origin, Host, BASE_URL set)
    assert record.args == ("", "http://evil.lan", "app:8000", False)
    assert "set BASE_URL" in record.msg
