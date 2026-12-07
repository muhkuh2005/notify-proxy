"""Security events on the logger `app.security` (RFC 0011, ASVS v5.0.0-16.3).

Each test names the acceptance criterion of docs/rfc/0011-log-security-events.md
section 6 it covers. "Lines" are the records of the logger `app.security`;
"no secret" means the string occurs in no record of an `app*` logger.
"""
import asyncio
import base64
import logging
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.security import HTTPBasicCredentials
from fastapi.testclient import TestClient
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from app import auth, ratelimit
from app.database import SessionLocal, get_db
from app.main import app as main_app
from app.models import AuditLog, Bot, Destination, DestinationType, Project, User
from app.routes import auth as auth_routes
from tests.test_oauth_flow import _enable_oauth, _fake_request, _FakeClient, _patch_client
from tests.test_proxy_auth import _req as _proxy_req

PEER = ("10.0.0.2", 50000)  # a trusted proxy under the default TRUSTED_PROXIES


def _lines(caplog) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == "app.security"]


def _messages(caplog) -> list[str]:
    return [r.getMessage() for r in _lines(caplog)]


def _assert_no_secret(caplog, *secrets: str) -> None:
    for record in caplog.records:
        if record.name.startswith("app"):
            message = record.getMessage()
            for secret in secrets:
                assert secret not in message, (record.name, message)


def _basic_header(user: str, password: str) -> str:
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


@pytest.fixture
def debug_log(caplog):
    caplog.set_level(logging.DEBUG)
    return caplog


@pytest.fixture
def db():
    """A session shared with the route handlers (one SQLite connection), and
    empty user, bot, destination and project tables before and after."""
    s = SessionLocal()

    def clear():
        s.rollback()
        for model in (Destination, Bot, Project, User, AuditLog):
            s.query(model).delete()
        s.commit()

    clear()
    main_app.dependency_overrides[get_db] = lambda: s
    try:
        yield s
    finally:
        main_app.dependency_overrides.pop(get_db, None)
        clear()
        s.close()


def _client(ip: str = "203.0.113.7") -> TestClient:
    return TestClient(main_app, client=PEER, headers={"x-forwarded-for": ip})


# ── Basic mode ──────────────────────────────────────────────────────────────
def test_v5_0_0_16_3_1_basic_failure_is_logged_without_password(debug_log):
    """AC 1."""
    r = _client().get("/admin", auth=("admin", "wrong-pass-123"))
    assert r.status_code == 401
    [line] = _lines(debug_log)
    assert line.levelno == logging.WARNING
    assert line.getMessage() == ("event=auth.basic_failure client_ip='203.0.113.7' route='/admin' "
                                 "reason='bad_credentials' user='admin'")
    _assert_no_secret(debug_log, "wrong-pass-123", _basic_header("admin", "wrong-pass-123").split()[1])


def test_v5_0_0_16_3_1_basic_missing_credentials_is_logged(debug_log):
    """AC 2."""
    assert _client().get("/admin").status_code == 401
    [line] = _lines(debug_log)
    assert line.levelno == logging.WARNING
    assert line.getMessage() == ("event=auth.basic_failure client_ip='203.0.113.7' route='/admin' "
                                 "reason='no_credentials'")


# ── Webhooks ────────────────────────────────────────────────────────────────
def test_v5_0_0_16_3_2_unknown_webhook_token_is_logged_without_token(debug_log, db):
    """AC 3."""
    r = _client("198.51.100.23").post("/webhook/tok-unknown-123", json={})
    assert r.status_code == 404
    [line] = _lines(debug_log)
    assert line.levelno == logging.WARNING
    assert line.getMessage() == "event=webhook.unknown_token client_ip='198.51.100.23' route='/webhook/{token}'"
    _assert_no_secret(debug_log, "tok-unknown-123")


def test_v5_0_0_16_3_2_wrong_coolify_token_is_logged_without_token(debug_log):
    """AC 4."""
    r = _client("198.51.100.23").post("/webhook/coolify/wrong-token-456", json={})
    assert r.status_code == 404
    [line] = _lines(debug_log)
    assert line.levelno == logging.WARNING
    assert line.getMessage() == ("event=webhook.unknown_token client_ip='198.51.100.23' "
                                 "route='/webhook/coolify/{token}'")
    _assert_no_secret(debug_log, "wrong-token-456", "test-incoming-token")


# ── Rate limits ─────────────────────────────────────────────────────────────
@pytest.fixture
def ratelimit_clock(monkeypatch, fresh_limiter):
    """An empty limiter (fresh_limiter) and the clock it reads."""
    now = SimpleNamespace(t=1000.0)
    monkeypatch.setattr(ratelimit, "time", SimpleNamespace(monotonic=lambda: now.t))
    return now


def _limited_app_client(ip: str) -> TestClient:
    async def ok(request):
        return PlainTextResponse("ok")

    sub = Starlette(routes=[Route("/webhook/x", ok)])
    sub.add_middleware(ratelimit.RateLimitMiddleware)
    return TestClient(sub, client=PEER, headers={"x-forwarded-for": ip})


def test_v5_0_0_16_3_3_rate_limit_is_logged_once_per_period(debug_log, ratelimit_clock, override_settings):
    """AC 5."""
    override_settings(ratelimit_webhook_per_min=2)
    first = _limited_app_client("198.51.100.51")
    assert [first.get("/webhook/x").status_code for _ in range(5)] == [200, 200, 429, 429, 429]
    line = "event=ratelimit.exceeded client_ip='198.51.100.51' bucket='webhook' limit='2'"
    assert _messages(debug_log) == [line]
    assert _lines(debug_log)[0].levelno == logging.WARNING

    ratelimit_clock.t += 60.5  # past dq[0] + WINDOW: a new limited period
    assert [first.get("/webhook/x").status_code for _ in range(3)] == [200, 200, 429]
    assert _messages(debug_log) == [line, line]

    second = _limited_app_client("198.51.100.52")
    assert [second.get("/webhook/x").status_code for _ in range(3)] == [200, 200, 429]
    assert _messages(debug_log)[2] == "event=ratelimit.exceeded client_ip='198.51.100.52' bucket='webhook' limit='2'"
    assert len(_lines(debug_log)) == 3


def test_rate_limit_zero_logs_once_per_window(debug_log, ratelimit_clock, override_settings):
    """AC 6."""
    override_settings(ratelimit_webhook_per_min=0)
    client = _limited_app_client("198.51.100.60")
    assert [client.get("/webhook/x").status_code for _ in range(3)] == [429, 429, 429]
    assert len(_lines(debug_log)) == 1
    ratelimit_clock.t += 61
    assert client.get("/webhook/x").status_code == 429
    assert _messages(debug_log) == ["event=ratelimit.exceeded client_ip='198.51.100.60' bucket='webhook' limit='0'"] * 2


def test_v5_0_0_16_3_3_basic_limit_is_logged_once_per_period(debug_log, ratelimit_clock, override_settings):
    """AC 21."""
    override_settings(ratelimit_enabled=True, ratelimit_login_per_min=2)
    client = _client("203.0.113.21")
    codes = [client.get("/admin", auth=("admin", "wrong-pass-21")).status_code for _ in range(5)]
    assert codes == [401, 401, 429, 429, 429]
    failure = ("event=auth.basic_failure client_ip='203.0.113.21' route='/admin' "
               "reason='bad_credentials' user='admin'")
    assert _messages(debug_log) == [
        failure, failure,
        "event=ratelimit.exceeded client_ip='203.0.113.21' route='/admin' bucket='basic' limit='2'",
    ]


def test_limited_until_is_swept_and_evicted_with_its_key(monkeypatch, fresh_limiter):
    """RFC 0011 3.3: past entries go with the sweep, evicted keys with the cap."""
    assert ratelimit._allow("a", 0, 0.0) is False
    assert ratelimit.first_denial("a", 0.0) is True
    assert ratelimit.first_denial("a", 60.0) is False      # still inside the period
    assert ratelimit._allow("b", 1, 61.0) is True           # sweep: "a" is past
    assert "a" not in ratelimit._limited_until
    monkeypatch.setattr(ratelimit, "MAX_KEYS", 1)
    assert ratelimit._allow("b", 1, 62.0) is False
    assert ratelimit.first_denial("b", 62.0) is True
    ratelimit._allow("c", 1, 63.0)                          # evicts "b"
    assert "b" not in ratelimit._limited_until


# ── OAuth ───────────────────────────────────────────────────────────────────
def _callback(db, provider: str = "github"):
    return asyncio.run(auth_routes.oauth_callback(provider, _fake_request(), db))


@pytest.fixture
def oauth(monkeypatch, override_settings, db):
    override_settings(oauth_admin_emails=frozenset())
    _enable_oauth(override_settings)

    def use(client):
        _patch_client(monkeypatch, client)

    return use


def test_v5_0_0_16_3_1_oauth_callback_error_is_logged(debug_log, oauth, db):
    """AC 7."""
    oauth(_FakeClient(raise_token=True))
    assert _callback(db).headers["location"] == "/login?error=auth"
    [line] = _lines(debug_log)
    assert line.levelno == logging.WARNING
    message = line.getMessage()
    for part in ("event=auth.login_failure", "provider='github'", "reason='callback_error'"):
        assert part in message
    assert "state mismatch" not in message  # the diagnostic line keeps the exception text


def test_v5_0_0_16_3_1_oauth_without_subject_is_logged(debug_log, oauth, db):
    """AC 8."""
    oauth(_FakeClient(token={"access_token": "t"}, responses={"user": {"login": "nosub", "email": "n@x"}}))
    assert _callback(db).headers["location"] == "/login?error=userinfo"
    [line] = _lines(debug_log)
    assert line.levelno == logging.WARNING
    assert "event=auth.login_failure" in line.getMessage()
    assert "reason='no_subject'" in line.getMessage()


def test_v5_0_0_16_3_1_oauth_success_is_logged_once(debug_log, oauth, db):
    """AC 9."""
    oauth(_FakeClient(token={"access_token": "gho_secret_token_789"},
                      responses={"user": {"id": 1, "login": "alice", "email": "alice@example.com"}}))
    _callback(db)
    user = db.query(User).filter(User.provider == "github", User.provider_sub == "1").one()
    [line] = _lines(debug_log)
    assert line.levelno == logging.INFO
    message = line.getMessage()
    for part in ("event=auth.login_success", "provider='github'", f"user_id='{user.id}'",
                 "user='alice@example.com'", f"status='{user.status}'"):
        assert part in message
    assert user.status in ("approved", "pending")
    _assert_no_secret(debug_log, "gho_secret_token_789")


def test_v5_0_0_16_3_1_oauth_blocked_user_is_logged(debug_log, oauth, db):
    """AC 10."""
    db.add(User(provider="github", provider_sub="4", email="mallory@example.com", role="user", status="blocked"))
    db.commit()
    oauth(_FakeClient(token={"access_token": "t"},
                      responses={"user": {"id": 4, "login": "mallory", "email": "mallory@example.com"}}))
    assert _callback(db).headers["location"] == "/login?error=blocked"
    [line] = _lines(debug_log)
    assert line.levelno == logging.WARNING
    assert "event=auth.login_denied" in line.getMessage()
    assert "reason='blocked'" in line.getMessage()
    assert "login_success" not in line.getMessage()


# ── Proxy mode ──────────────────────────────────────────────────────────────
@pytest.fixture
def proxy(override_settings, db):
    override_settings(oauth_enabled_providers=(), proxy_auth_enabled=True,
                      proxy_auth_trusted_proxies="10.0.0.0/8", oauth_admin_emails=frozenset())
    return db


def test_v5_0_0_16_3_1_proxy_header_from_untrusted_peer_is_logged(debug_log, proxy):
    """AC 11."""
    assert auth._proxy_user(_proxy_req("203.0.113.9", {"x-authentik-uid": "alice"}), proxy) is None
    [line] = _lines(debug_log)
    assert line.levelno == logging.WARNING
    for part in ("event=auth.login_failure", "provider='proxy'", "reason='untrusted_peer'", "user='alice'"):
        assert part in line.getMessage()
    assert auth._proxy_user(_proxy_req("203.0.113.9", {}), proxy) is None
    assert len(_lines(debug_log)) == 1


def test_v5_0_0_16_3_1_proxy_login_success_on_change_and_blocked_denial(debug_log, proxy):
    """AC 12."""
    headers = {"x-authentik-uid": "alice"}
    u = auth._proxy_user(_proxy_req("10.1.2.3", headers), proxy)
    [line] = _lines(debug_log)
    assert line.levelno == logging.INFO
    for part in ("event=auth.login_success", "provider='proxy'", "user='alice'", f"user_id='{u.id}'"):
        assert part in line.getMessage()

    auth._proxy_user(_proxy_req("10.1.2.3", headers), proxy)  # nothing changed
    assert len(_lines(debug_log)) == 1

    headers = {"x-authentik-uid": "alice", "x-authentik-name": "Alice A"}
    auth._proxy_user(_proxy_req("10.1.2.3", headers), proxy)
    assert len(_lines(debug_log)) == 2
    assert "event=auth.login_success" in _messages(debug_log)[1]

    u.status, u.role = "blocked", "admin"
    proxy.commit()
    for guard in (auth.require_user, auth.require_admin):
        with pytest.raises(HTTPException) as ei:
            guard(_proxy_req("10.1.2.3", headers), proxy, None)
        assert (ei.value.status_code, ei.value.detail) == (403, "Account blocked")
    denials = _lines(debug_log)[2:]
    assert len(denials) == 2
    for record in denials:
        assert record.levelno == logging.WARNING
        for part in ("event=auth.login_denied", "provider='proxy'", "reason='blocked'"):
            assert part in record.getMessage()


# ── No secrets at DEBUG ─────────────────────────────────────────────────────
def _basic_scenario():
    password = "wrong-pass-123"
    header = _basic_header("admin", password)
    _client().get("/admin", headers={"authorization": header, "cookie": "session=cookie-secret-1"})
    return [password, header, header.split()[1], "cookie-secret-1"]


def _webhook_scenario():
    _client().post("/webhook/tok-unknown-123", json={"secret": "body-secret-1"},
                   headers={"cookie": "session=cookie-secret-3"})
    return ["tok-unknown-123", "body-secret-1", "cookie-secret-3"]


def _coolify_scenario():
    _client().post("/webhook/coolify/wrong-token-456", json={"secret": "body-secret-4"},
                   headers={"cookie": "session=cookie-secret-4"})
    return ["wrong-token-456", "test-incoming-token", "body-secret-4", "cookie-secret-4"]


def _oauth_scenario(db, monkeypatch, override_settings):
    override_settings(oauth_admin_emails=frozenset())
    _enable_oauth(override_settings)
    _patch_client(monkeypatch, _FakeClient(token={"access_token": "gho_secret_token_789"},
                                           responses={"user": {"id": 9, "login": "alice",
                                                               "email": "alice@example.com"}}))
    _callback(db)
    return ["gho_secret_token_789"]


@pytest.mark.parametrize("scenario", ["basic", "webhook", "coolify", "oauth"])
def test_v5_0_0_16_2_5_no_secret_in_any_app_record_at_debug(debug_log, db, monkeypatch, override_settings,
                                                             scenario):
    """AC 13 (scenarios 1, 3, 4, 9) and AC 14 (the webhook body)."""
    if scenario == "oauth":
        secrets = _oauth_scenario(db, monkeypatch, override_settings)
    else:
        secrets = {"basic": _basic_scenario, "webhook": _webhook_scenario, "coolify": _coolify_scenario}[scenario]()
    assert len(_lines(debug_log)) == 1
    _assert_no_secret(debug_log, *secrets)


# ── Log injection ───────────────────────────────────────────────────────────
def test_v5_0_0_16_4_1_user_name_cannot_forge_log_lines(debug_log):
    """AC 15."""
    request = SimpleNamespace(client=SimpleNamespace(host="203.0.113.7"), headers={}, scope={})
    for name in ("x\r\nINFO app.security event=auth.login_success", "evil\x1b[2J\t "):
        with pytest.raises(HTTPException) as ei:
            auth._check_basic(request, HTTPBasicCredentials(username=name, password="pw"))
        assert ei.value.status_code == 401
    forged, escaped = _messages(debug_log)
    assert "user='xINFO app.security event=auth.login_success'" in forged
    for message in (forged, escaped):
        for raw in ("\r", "\n", "\x1b", "\t", " "):
            assert raw not in message
    for escape in ("\\x1b", "\\t", "\\u2028"):
        assert escape in escaped


def test_v5_0_0_16_4_1_header_values_cannot_forge_log_lines(debug_log, proxy):
    """AC 16."""
    request = _proxy_req("203.0.113.9", {"x-authentik-uid": "alice\tevent=auth.login_success"})
    assert auth._proxy_user(request, proxy) is None
    [line] = _messages(debug_log)
    assert "user='alice\\tevent=auth.login_success'" in line
    assert "\t" not in line

    r = TestClient(main_app, client=PEER).post("/webhook/tok-unknown-16", json={},
                                               headers={"x-forwarded-for": "203.0.113.7\x1b[31m"})
    assert r.status_code == 404
    line = _messages(debug_log)[1]
    assert line.startswith("event=webhook.unknown_token client_ip='10.0.0.2' ")
    assert "\x1b" not in line


def test_log_event_format(caplog):
    """AC 17."""
    from app import security_log

    caplog.set_level(logging.DEBUG)
    request = SimpleNamespace(client=SimpleNamespace(host="192.0.2.1"), headers={}, scope={})
    security_log.log_event(logging.WARNING, "test.event", request, skipped=None, long="x" * 500, number=3)
    routed = SimpleNamespace(client=None, headers={}, scope={"route": SimpleNamespace(path="/p/{id}")})
    security_log.log_event(logging.INFO, "test.routed", routed)
    assert _messages(caplog) == [
        f"event=test.event client_ip='192.0.2.1' long='{'x' * 200}' number='3'",
        "event=test.routed client_ip='unknown' route='/p/{id}'",
    ]
    assert security_log.for_log(None) == ""


# ── Authorization denials (real guards, OAuth session) ──────────────────────
def _user(db, sub: str, **kw) -> User:
    u = User(provider="github", provider_sub=sub, email=f"{sub}@example.com", name=sub,
             role="user", status="approved", **kw)
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


def _session_client(uid: int) -> TestClient:
    """The real app with an OAuth session for uid (the test app has no SessionMiddleware)."""
    async def with_session(scope, receive, send):
        scope["session"] = {"uid": uid}
        await main_app(scope, receive, send)

    return TestClient(with_session, client=PEER, headers={"x-forwarded-for": "192.0.2.10"})


@pytest.fixture
def oauth_users(db, override_settings):
    override_settings(oauth_enabled_providers=("github",), proxy_auth_enabled=False)
    assert auth.oauth_enabled()
    return _user(db, "alice"), _user(db, "bob")


def test_v5_0_0_16_3_2_admin_only_denial_is_logged(debug_log, oauth_users):
    """AC 18."""
    _, bob = oauth_users
    r = _session_client(bob.id).get("/admin/users")
    assert (r.status_code, r.json()) == (403, {"detail": "Admin only"})
    [line] = _lines(debug_log)
    assert line.levelno == logging.WARNING
    assert line.getMessage() == ("event=authz.denied client_ip='192.0.2.10' route='/admin/users' "
                                 f"reason='admin_only' user_id='{bob.id}' user='bob@example.com'")


def test_v5_0_0_16_3_2_ownership_denial_is_logged(debug_log, oauth_users, db):
    """AC 19."""
    alice, bob = oauth_users
    bot = Bot(name="alice-bot", type=DestinationType.ntfy, ntfy_url="https://n", owner_id=alice.id,
              visibility="private")
    project = Project(name="sec-log-project")
    db.add_all([bot, project])
    db.commit()
    dest = Destination(project_id=project.id, bot_id=bot.id, type=DestinationType.ntfy, ntfy_topic="t",
                       owner_id=alice.id, visibility="private")
    db.add(dest)
    db.commit()

    client = _session_client(bob.id)
    r = client.post(f"/admin/bots/{bot.id}/delete")
    assert (r.status_code, r.json()) == (403, {"detail": "Not allowed for this resource"})
    r = client.post(f"/admin/destinations/{dest.id}/toggle")
    assert (r.status_code, r.json()) == (403, {"detail": "Not allowed for this resource"})
    tail = f"reason='not_owner' user_id='{bob.id}' user='bob@example.com'"
    assert _messages(debug_log) == [
        f"event=authz.denied client_ip='192.0.2.10' route='/admin/bots/{{bot_id}}/delete' {tail}",
        f"event=authz.denied client_ip='192.0.2.10' route='/admin/destinations/{{dest_id}}/toggle' {tail}",
    ]


def test_v5_0_0_16_3_2_bot_use_denial_is_logged(debug_log, oauth_users, db):
    """AC 20."""
    alice, bob = oauth_users
    bot = Bot(name="alice-private", type=DestinationType.ntfy, ntfy_url="https://n", owner_id=alice.id,
              visibility="private")
    project = Project(name="sec-log-project-2")
    db.add_all([bot, project])
    db.commit()
    r = _session_client(bob.id).post(f"/admin/projects/{project.id}/destinations/add",
                                     data={"bot_id": bot.id, "ntfy_topic": "t"})
    assert (r.status_code, r.json()) == (403, {"detail": "Not allowed to use this bot"})
    [line] = _lines(debug_log)
    assert line.getMessage() == (
        "event=authz.denied client_ip='192.0.2.10' route='/admin/projects/{project_id}/destinations/add' "
        f"reason='bot_not_usable' user_id='{bob.id}' user='bob@example.com'")
