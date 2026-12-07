"""Audit log of admin changes (RFC 0013, docs/rfc/0013-audit-log-admin-changes.md).

Each test is one acceptance criterion of section 6 ("AC n"). Basic-mode HTTP
tests share one SQLite session with the route handlers (the `db` fixture, as in
tests/test_admin_routes.py); OAuth tests wrap the app with a session the way
tests/test_security_log.py does. No test touches the network: every notifier
call is stubbed and Coolify is mocked with respx.
"""
import asyncio
from collections.abc import Callable
from datetime import timedelta

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError

from app import auth
from app.config import get_settings
from app.database import SessionLocal, get_db
from app.main import app
from app.models import AuditLog, Bot, Destination, DestinationType, FilterMode, Project, Setting, User
from app.routes import admin as admin_routes
from app.routes import auth as auth_routes
from app.routes import webhook
from app.security_headers import CSP
from app.services import verification
from app.util import now_utc
from tests.test_proxy_auth import _req as _proxy_req

AUTH = ("admin", "test-password")
COOLIFY = "https://cf.example.test"
VBOT_KEY = "verification_bot_token"
ROW_FIELDS = ("actor", "actor_id", "action", "target_type", "target_id", "target_name", "detail")


# ── Fixtures ────────────────────────────────────────────────────────────────
@pytest.fixture
def db():
    s = SessionLocal()
    app.dependency_overrides[get_db] = lambda: s
    try:
        yield s
    finally:
        app.dependency_overrides.pop(get_db, None)
        s.rollback()
        s.close()


@pytest.fixture(autouse=True)
def clean(db):
    """Empty tables before and after: other modules (e.g. tests/test_api.py) leave rows behind."""
    def wipe():
        db.rollback()
        # Expire pending verification codes (they outlive their destination).
        later = verification.now_utc() + timedelta(minutes=11)
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(verification, "now_utc", lambda: later)
            verification.get_by_dest(0)
        for model in (Destination, Bot, Project, Setting, AuditLog, User):
            db.query(model).delete()
        db.commit()

    wipe()
    yield
    wipe()


class Net:
    """Recorded results of the stubbed notifier calls."""

    def __init__(self):
        self.updates: list[dict] = []
        self.resolve_chat: dict[str, str] = {}


@pytest.fixture(autouse=True)
def net(monkeypatch, override_settings):
    rec = Net()

    async def ok(*a, **k):
        return True

    async def send_detail(*a, **k):
        return True, None

    async def none(*a, **k):
        return None

    async def resolve_chat_id(token, handle):
        return rec.resolve_chat.get(handle)

    async def get_updates(token):
        return rec.updates

    async def resolve_channel_id(*a, **k):
        return "mm-chan-id"

    for mod in ("ntfy", "telegram", "mattermost", "slack", "discord", "email"):
        monkeypatch.setattr(f"app.notifiers.{mod}.send", ok)
    monkeypatch.setattr("app.notifiers.telegram.send_detail", send_detail)
    monkeypatch.setattr("app.notifiers.telegram.get_me", none)
    monkeypatch.setattr("app.notifiers.telegram.resolve_chat_id", resolve_chat_id)
    monkeypatch.setattr("app.notifiers.telegram.get_updates", get_updates)
    monkeypatch.setattr("app.notifiers.mattermost.resolve_channel_id", resolve_channel_id)
    env = {k: v for k, v in get_settings().env.items() if k != "VERIFICATION_BOT_TOKEN"}
    override_settings(verification_bot_token="", env=env, coolify_base_url=COOLIFY, coolify_token="cf-tok")
    return rec


@pytest.fixture
def client():
    return TestClient(app)


@pytest.fixture
def oauth(override_settings):
    override_settings(oauth_enabled_providers=("github",), proxy_auth_enabled=False)
    assert auth.oauth_enabled()


# ── Helpers ─────────────────────────────────────────────────────────────────
def _add(db, obj):
    db.add(obj)
    db.commit()
    db.refresh(obj)
    return obj


def _project(db, name="p", **kw) -> Project:
    return _add(db, Project(name=name, **kw))


def _bot(db, name="b", type_=DestinationType.ntfy, **kw) -> Bot:
    defaults = {
        DestinationType.ntfy: {"ntfy_url": "https://ntfy.example"},
        DestinationType.telegram: {"telegram_bot_token": "tg-tok"},
        DestinationType.email: {"smtp_host": "smtp.example", "smtp_from": "n@example.com"},
    }.get(type_, {})
    return _add(db, Bot(name=name, type=type_, **{**defaults, **kw}))


def _dest(db, project, bot, **kw) -> Destination:
    fields = {"ntfy_topic": "t"} if bot.type == DestinationType.ntfy else {}
    return _add(db, Destination(project_id=project.id, bot_id=bot.id, type=bot.type, **{**fields, **kw}))


def _user(db, sub, role="user", status="approved") -> User:
    return _add(db, User(provider="github", provider_sub=sub, email=f"{sub}@example.com", name=sub,
                         role=role, status=status))


def _rows(db) -> list[tuple]:
    db.expire_all()
    return [tuple(getattr(r, f) for f in ROW_FIELDS) for r in db.query(AuditLog).order_by(AuditLog.id)]


def _row(action, target_type, target_id, target_name, detail=None, actor="admin", actor_id=None):
    return (actor, actor_id, action, target_type, target_id, target_name, detail)


def _session_client(uid: int) -> TestClient:
    """The real app with an OAuth session for uid (the test app has no SessionMiddleware)."""
    async def with_session(scope, receive, send):
        scope["session"] = {"uid": uid}
        await app(scope, receive, send)

    return TestClient(with_session)


def _coolify_mock(router: respx.MockRouter) -> None:
    router.get(f"{COOLIFY}/api/v1/applications").mock(return_value=httpx.Response(200, json=[
        {"uuid": "a-a", "name": "a"}, {"uuid": "a-b", "name": "b"}, {"uuid": "a-c", "name": "c"},
    ]))
    router.get(f"{COOLIFY}/api/v1/servers").mock(return_value=httpx.Response(200, json=[
        {"uuid": "s-d", "name": "d"},
    ]))
    router.get(f"{COOLIFY}/api/v1/projects").mock(return_value=httpx.Response(200, json=[]))


def _dname(project, bot) -> str:
    return f"{project.name} / {bot.name}"


# ── AC 1: every route writes its row ────────────────────────────────────────
# Each case prepares the database and returns (path, form data, expected rows).
Case = Callable[..., tuple[str, dict, Callable[[], list[tuple]]]]


def _case_user(action, route, **user_kw):
    def case(db, net):
        if action == "user.demoted":
            _user(db, "other-admin", role="admin")
        u = _user(db, f"target-{route}", **user_kw)
        return f"/admin/users/{u.id}/{route}", {}, lambda: [_row(action, "user", u.id, u.display)]
    return case


def _case_project_new(db, net):
    def expected():
        p = db.query(Project).filter(Project.name == "new-proj").one()
        return [_row("project.created", "project", p.id, "new-proj")]
    return "/admin/projects/new", {"name": "new-proj"}, expected


def _case_dest_add_ntfy(db, net):
    p, b = _project(db), _bot(db)

    def expected():
        d = db.query(Destination).one()
        return [_row("destination.created", "destination", d.id, "p / b")]
    return f"/admin/projects/{p.id}/destinations/add", {"bot_id": b.id, "ntfy_topic": "x"}, expected


def _case_dest_add_slack_tested(db, net):
    p, b = _project(db), _bot(db, type_=DestinationType.slack, slack_url="https://hooks.example/x")

    def expected():
        d = db.query(Destination).one()
        return [_row("destination.created", "destination", d.id, "p / b"),
                _row("destination.tested", "destination", d.id, "p / b", "last_test_ok")]
    return f"/admin/projects/{p.id}/destinations/add", {"bot_id": b.id}, expected


def _case_dest_add_pending_verification(db, net):
    p, b = _project(db), _bot(db, type_=DestinationType.telegram)
    _add(db, Setting(key=VBOT_KEY, value="vbot-tok"))

    def expected():
        d = db.query(Destination).one()
        return [_row("destination.created", "destination", d.id, "p / b")]
    return f"/admin/projects/{p.id}/destinations/add", {"bot_id": b.id, "telegram_chat_id": "@private"}, expected


def _case_dest_update(route, data, detail):
    def case(db, net):
        p, b = _project(db), _bot(db)
        d = _dest(db, p, b)
        return f"/admin/destinations/{d.id}/{route}", data, lambda: [
            _row("destination.updated", "destination", d.id, "p / b", detail)]
    return case


def _case_dest_toggle_off(db, net):
    p, b = _project(db), _bot(db)
    d = _dest(db, p, b, enabled=True)
    return f"/admin/destinations/{d.id}/toggle", {}, lambda: [
        _row("destination.disabled", "destination", d.id, "p / b")]


def _case_dest_toggle_on_tested(db, net):
    p, b = _project(db), _bot(db, type_=DestinationType.telegram)
    d = _dest(db, p, b, enabled=False, telegram_chat_id="42")
    return f"/admin/destinations/{d.id}/toggle", {}, lambda: [
        _row("destination.enabled", "destination", d.id, "p / b"),
        _row("destination.tested", "destination", d.id, "p / b", "last_test_ok")]


def _case_dest_delete(db, net):
    p, b = _project(db), _bot(db)
    d = _dest(db, p, b)
    return f"/admin/destinations/{d.id}/delete", {}, lambda: [
        _row("destination.deleted", "destination", d.id, "p / b")]


def _case_dest_test(db, net):
    p, b = _project(db), _bot(db, type_=DestinationType.telegram)
    d = _dest(db, p, b, telegram_chat_id="42")
    return f"/admin/destinations/{d.id}/test", {}, lambda: [
        _row("destination.tested", "destination", d.id, "p / b", "last_test_ok")]


def _case_verify_poll(db, net):
    p, b = _project(db), _bot(db, type_=DestinationType.telegram)
    _add(db, Setting(key=VBOT_KEY, value="vbot-tok"))
    d = _dest(db, p, b, enabled=False, telegram_chat_label="@private")
    code = verification.create(d.id, "@private")
    net.updates = [{"message": {"text": f"hi {code}", "chat": {"id": 777}}}]
    return f"/admin/destinations/{d.id}/verify-poll", {"code": code}, lambda: [
        _row("destination.verified", "destination", d.id, "p / b", "enabled,telegram_chat_id"),
        _row("destination.tested", "destination", d.id, "p / b", "last_test_ok")]


def _case_project(action, route, data=None, detail=None, **project_kw):
    def case(db, net):
        p = _project(db, "proj", **project_kw)
        return f"/admin/projects/{p.id}/{route}", data or {}, lambda: [
            _row(action, "project", p.id, "proj", detail)]
    return case


def _case_sync(db, net):
    _project(db, "c")
    _project(db, "d (server)", coolify_server_uuid="s-d")
    return "/admin/sync-coolify", {}, lambda: [
        _row("coolify.synced", "coolify", None, None, "created=2,updated=1")]


def _case_settings_save(db, net):
    return "/admin/settings", {"verification_bot_token": "vbot-new"}, lambda: [
        _row("setting.updated", "setting", None, VBOT_KEY)]


def _case_settings_clear(db, net):
    _add(db, Setting(key=VBOT_KEY, value="vbot-old"))
    return "/admin/settings/clear-verification-bot", {}, lambda: [
        _row("setting.deleted", "setting", None, VBOT_KEY)]


def _case_bot_new(db, net):
    def expected():
        b = db.query(Bot).one()
        return [_row("bot.created", "bot", b.id, "new-bot")]
    return "/admin/bots/new", {"name": "new-bot", "bot_type": "ntfy", "ntfy_url": "https://n"}, expected


def _case_bot_update(db, net):
    b = _bot(db, ntfy_token="old")
    return f"/admin/bots/{b.id}", {"name": "b", "ntfy_token": "rotated"}, lambda: [
        _row("bot.updated", "bot", b.id, "b", "ntfy_token")]


def _case_bot_visibility(db, net):
    b = _bot(db)
    return f"/admin/bots/{b.id}/visibility", {"visibility": "global"}, lambda: [
        _row("bot.updated", "bot", b.id, "b", "visibility")]


def _case_bot_delete(db, net):
    b = _bot(db)
    return f"/admin/bots/{b.id}/delete", {}, lambda: [_row("bot.deleted", "bot", b.id, "b")]


ROUTE_CASES: dict[str, Case] = {
    "user-approve": _case_user("user.approved", "approve", status="pending"),
    "user-block": _case_user("user.blocked", "block"),
    "user-promote": _case_user("user.promoted", "promote"),
    "user-demote": _case_user("user.demoted", "demote", role="admin"),
    "user-delete": _case_user("user.deleted", "delete"),
    "project-new": _case_project_new,
    "destination-add": _case_dest_add_ntfy,
    "destination-add-tested": _case_dest_add_slack_tested,
    "destination-add-pending-verification": _case_dest_add_pending_verification,
    "destination-filter": _case_dest_update("filter", {"filter_mode": "errors_only"}, "filter_mode"),
    "destination-events": _case_dest_update("events", {"event_filter": "deployment"}, "event_filter"),
    "destination-visibility": _case_dest_update("visibility", {"visibility": "global"}, "visibility"),
    "destination-toggle-off": _case_dest_toggle_off,
    "destination-toggle-on-tested": _case_dest_toggle_on_tested,
    "destination-delete": _case_dest_delete,
    "project-delete": _case_project("project.deleted", "delete"),
    "project-regenerate-token": _case_project("project.token_regenerated", "regenerate-token"),
    "project-filter": _case_project("project.updated", "filter", {"filter_mode": "errors_only"}, "filter_mode"),
    "project-events": _case_project("project.updated", "events", {"event_filter": "deployment"}, "event_filter"),
    "project-set-default": _case_project("project.default_set", "set-default"),
    "project-unset-default": _case_project("project.default_unset", "unset-default", is_default=True),
    "sync-coolify": _case_sync,
    "destination-test": _case_dest_test,
    "settings-save": _case_settings_save,
    "settings-clear-verification-bot": _case_settings_clear,
    "bot-new": _case_bot_new,
    "bot-update": _case_bot_update,
    "bot-visibility": _case_bot_visibility,
    "bot-delete": _case_bot_delete,
    "destination-verify-poll": _case_verify_poll,
}


@pytest.mark.parametrize("name", ROUTE_CASES)
def test_every_admin_route_writes_its_audit_row(name, client, db, net):
    """AC 1."""
    path, data, expected = ROUTE_CASES[name](db, net)
    start = now_utc().replace(tzinfo=None)  # SQLite returns naive UTC
    with respx.mock(assert_all_called=False) as router:
        _coolify_mock(router)
        r = client.post(path, data=data, auth=AUTH, follow_redirects=False)
    assert r.status_code == 303, r.text
    assert _rows(db) == expected()
    for row in db.query(AuditLog):
        assert start <= row.created_at <= now_utc().replace(tzinfo=None)


def test_route_cases_cover_every_state_changing_route():
    # 27 routes: the five user routes and 22 admin routes (two cases add a variant).
    routes = admin_routes.router.routes + auth_routes.router.routes
    paths = {route.path for route in routes if "POST" in getattr(route, "methods", ())}
    assert len(paths) == 27


# ── AC 2: OAuth actor ───────────────────────────────────────────────────────
def test_oauth_admin_is_recorded_with_name_and_id(db, oauth):
    alice = _user(db, "alice", role="admin")
    r = _session_client(alice.id).post("/admin/projects/new", data={"name": "by-alice"},
                                       follow_redirects=False)
    assert r.status_code == 303
    p = db.query(Project).filter(Project.name == "by-alice").one()
    assert _rows(db) == [_row("project.created", "project", p.id, "by-alice",
                              actor=alice.display, actor_id=alice.id)]


# ── AC 3: changed field names only ──────────────────────────────────────────
def test_update_records_changed_field_names_only(client, db):
    b = _bot(db, "mail", DestinationType.email, smtp_password="pw-1", smtp_user="u")
    form = {"name": "mail-2", "smtp_password": "pw-2", "smtp_user": "u", "smtp_host": "smtp.example",
            "smtp_from": "n@example.com"}
    assert client.post(f"/admin/bots/{b.id}", data=form, auth=AUTH, follow_redirects=False).status_code == 303
    assert client.post(f"/admin/bots/{b.id}", data=form, auth=AUTH, follow_redirects=False).status_code == 303
    assert _rows(db) == [_row("bot.updated", "bot", b.id, "mail-2", "name,smtp_password"),
                         _row("bot.updated", "bot", b.id, "mail-2", None)]


# ── AC 4: failed requests ───────────────────────────────────────────────────
def test_failed_request_writes_no_row(client, db, oauth):
    p = _project(db)
    alice, bob = _user(db, "alice"), _user(db, "bob")
    foreign = _bot(db, "alice-bot", owner_id=alice.id)
    admin = _user(db, "root", role="admin")
    s = _session_client(admin.id)
    assert s.post("/admin/projects/9999/filter", data={"filter_mode": "all"}).status_code == 404
    assert s.post(f"/admin/projects/{p.id}/filter", data={"filter_mode": "bogus"}).status_code == 400
    assert _session_client(bob.id).post(f"/admin/bots/{foreign.id}/delete").status_code == 403
    assert _rows(db) == []


# ── AC 5: verify-poll ───────────────────────────────────────────────────────
def test_verify_poll_records_only_a_found_code(client, db, net):
    p, b = _project(db), _bot(db, type_=DestinationType.telegram)
    _add(db, Setting(key=VBOT_KEY, value="vbot-tok"))
    d = _dest(db, p, b, enabled=False, telegram_chat_label="@private")
    code = verification.create(d.id, "@private")
    path = f"/admin/destinations/{d.id}/verify-poll"

    assert client.post(path, data={"code": "WRONG"}, auth=AUTH, follow_redirects=False).status_code == 303
    assert client.post(path, data={"code": code}, auth=AUTH, follow_redirects=False).status_code == 303
    assert _rows(db) == []  # no update carries the code yet

    net.updates = [{"message": {"text": code, "chat": {"id": 777}}}]
    assert client.post(path, data={"code": code}, auth=AUTH, follow_redirects=False).status_code == 303
    assert [r[2:] for r in _rows(db)] == [
        ("destination.verified", "destination", d.id, "p / b", "enabled,telegram_chat_id"),
        ("destination.tested", "destination", d.id, "p / b", "last_test_ok"),
    ]


# ── AC 6: Coolify sync ──────────────────────────────────────────────────────
def test_coolify_sync_writes_one_row_with_counts(client, db):
    _project(db, "c")
    _project(db, "d (server)", coolify_server_uuid="s-d")
    with respx.mock as router:
        _coolify_mock(router)
        r = client.post("/admin/sync-coolify", auth=AUTH, follow_redirects=False)
    assert r.headers["location"] == "/admin?synced=3"
    assert _rows(db) == [_row("coolify.synced", "coolify", None, None, "created=2,updated=1")]


# ── AC 7: dispatcher ────────────────────────────────────────────────────────
def test_dispatcher_disable_is_recorded_as_system(db, monkeypatch):
    async def dead(*a, **k):
        return False, "400 Bad Request: chat not found"
    monkeypatch.setattr("app.notifiers.telegram.send_detail", dead)
    p, b = _project(db, "dp"), _bot(db, "tg", DestinationType.telegram)
    d1 = _dest(db, p, b, telegram_chat_id="1")
    d2 = _dest(db, p, b, telegram_chat_id="2")

    db.expire_all()
    asyncio.run(webhook._dispatch(db.get(Project, p.id), {"status": "finished"}, db))
    assert _rows(db) == [_row("destination.disabled", "destination", d.id, "dp / tg", actor="system")
                         for d in (d1, d2)]

    db.query(AuditLog).delete()
    db.query(Destination).update({Destination.enabled: True})
    db.commit()
    asyncio.run(webhook._dispatch_in_background(p.id, {"status": "finished"}))
    assert _rows(db) == [_row("destination.disabled", "destination", d.id, "dp / tg", actor="system")
                         for d in (d1, d2)]


# ── AC 8: users at login ────────────────────────────────────────────────────
def test_login_creation_and_promotion_are_recorded_as_system(db, override_settings):
    db.query(User).delete()  # upsert_user makes the first user ever an admin
    db.commit()
    override_settings(oauth_admin_emails=frozenset())
    first = auth.upsert_user(db, "github", "1", "first@example.com", "First", True)
    second = auth.upsert_user(db, "github", "2", "second@example.com", "Second", True)
    auth.upsert_user(db, "github", "2", "second@example.com", "Second", True)  # unchanged
    assert first.is_admin and not second.is_admin
    assert _rows(db) == [
        _row("user.created", "user", first.id, "First", actor="system"),
        _row("user.promoted", "user", first.id, "First", actor="system"),
        _row("user.created", "user", second.id, "Second", actor="system"),
    ]

    override_settings(oauth_admin_emails=frozenset({"second@example.com"}))
    auth.upsert_user(db, "github", "2", "second@example.com", "Second", True)
    assert _rows(db)[-1] == _row("user.promoted", "user", second.id, "Second", actor="system")

    override_settings(proxy_auth_enabled=True, proxy_auth_trusted_proxies="10.0.0.0/8",
                      oauth_admin_emails=frozenset())
    proxied = auth._proxy_user(_proxy_req(), db)
    assert _rows(db)[-1] == _row("user.created", "user", proxied.id, "Alice", actor="system")


# ── AC 9: no secret in any row ──────────────────────────────────────────────
def _secret(field: str, round_: int) -> str:
    return f"SECRET-{field}-{round_}-7f3a9c"


SECRET_FIELDS = ("telegram_bot_token", "ntfy_token", "mattermost_token", "slack_url", "discord_url",
                 "smtp_password", "smtp_user")


def test_no_secret_value_reaches_any_audit_row(client, db, net):
    secrets = []

    def form(round_: int) -> dict:
        values = {f: _secret(f, round_) for f in SECRET_FIELDS}
        secrets.extend(values.values())
        return {**values, "ntfy_url": "https://n", "mattermost_url": "https://mm", "smtp_host": "smtp",
                "smtp_from": "n@example.com", "mattermost_team": "team", "smtp_port": "25"}

    def post(path, data=None):
        r = client.post(path, data=data or {}, auth=AUTH, follow_redirects=False)
        assert r.status_code == 303, (path, r.text)

    post("/admin/projects/new", {"name": "sp"})
    p = db.query(Project).one()
    for type_ in DestinationType:
        post("/admin/bots/new", {"name": f"bot-{type_}", "bot_type": type_.value, **form(1)})
    bots = {b.type: b for b in db.query(Bot)}
    for b in bots.values():
        post(f"/admin/bots/{b.id}", {"name": b.name, **form(2)})

    targets = {
        DestinationType.telegram: {"telegram_chat_id": "-100987654321"},
        DestinationType.ntfy: {"ntfy_topic": _secret("ntfy_topic", 1)},
        DestinationType.mattermost: {"mattermost_target": _secret("mattermost_target", 1)},
        DestinationType.email: {"email_to": "secret-recipient-7f3a9c@example.com"},
        DestinationType.slack: {},
        DestinationType.discord: {},
    }
    secrets.extend(v for t in targets.values() for v in t.values())
    for type_, fields in targets.items():
        post(f"/admin/projects/{p.id}/destinations/add", {"bot_id": bots[type_].id, **fields})
    for d in db.query(Destination).all():
        post(f"/admin/destinations/{d.id}/toggle")

    secrets.append(_secret("verification_bot_token", 1))
    post("/admin/settings", {"verification_bot_token": secrets[-1]})
    db.refresh(p)
    secrets.append(p.token)
    post(f"/admin/projects/{p.id}/regenerate-token")
    db.refresh(p)
    secrets.append(p.token)

    rows = db.query(AuditLog).all()
    assert len(rows) >= 20
    for row in rows:
        values = [str(getattr(row, c.key)) for c in AuditLog.__table__.columns]
        for secret in secrets:
            assert not any(secret in v for v in values), (secret, values)


# ── AC 10: one transaction ──────────────────────────────────────────────────
def test_row_and_change_share_one_transaction(client, db, monkeypatch):
    _bot(db, "taken")
    b = _bot(db, "mine")
    with pytest.raises(IntegrityError):
        client.post(f"/admin/bots/{b.id}", data={"name": "taken"}, auth=AUTH)
    db.rollback()
    assert db.get(Bot, b.id).name == "mine"
    assert _rows(db) == []

    p = _project(db)

    def broken(*a, **k):
        raise RuntimeError("audit write failed")
    monkeypatch.setattr("app.audit.record", broken)
    with pytest.raises(RuntimeError):
        client.post(f"/admin/projects/{p.id}/filter", data={"filter_mode": "off"}, auth=AUTH)
    db.rollback()
    db.expire_all()
    assert db.get(Project, p.id).filter_mode == FilterMode.all


# ── AC 11: the page ─────────────────────────────────────────────────────────
def test_audit_page_lists_newest_first_and_paginates(client, db, oauth):
    for i in range(1, 52):
        db.add(AuditLog(actor="x", action=f"project.t{i:02d}", target_type="project", target_id=i,
                        target_name=f"n{i:02d}"))
    db.commit()
    admin = _user(db, "root", role="admin")
    s = _session_client(admin.id)

    page1 = s.get("/admin/audit")
    assert page1.status_code == 200
    assert "project.t51" in page1.text and "project.t02" in page1.text
    assert "project.t01" not in page1.text
    assert page1.text.index("project.t51") < page1.text.index("project.t50")
    assert 'href="/admin/audit?page=2"' in page1.text and "?page=0" not in page1.text
    assert "UTC" in page1.text

    page2 = s.get("/admin/audit?page=2")
    assert "project.t01" in page2.text and "project.t02" not in page2.text
    assert 'href="/admin/audit?page=1"' in page2.text and "?page=3" not in page2.text
    assert s.get("/admin/audit?page=0").status_code == 422
    assert s.get("/admin/audit?page=99999999999999999999").status_code == 422  # not a SQLite overflow (500)
    assert "No entries." in s.get("/admin/audit?page=3").text

    assert 'href="/admin/audit"' in s.get("/admin").text
    plain = _user(db, "plain")
    assert 'href="/admin/audit"' not in _session_client(plain.id).get("/admin").text


# ── AC 12: admin only ───────────────────────────────────────────────────────
def test_audit_page_is_admin_only(db, oauth):
    plain = _user(db, "plain")
    blocked = _user(db, "blocked-admin", role="admin", status="blocked")
    assert _session_client(plain.id).get("/admin/audit").status_code == 403
    assert _session_client(blocked.id).get("/admin/audit").status_code == 403


def test_audit_page_requires_basic_credentials(client):
    assert client.get("/admin/audit").status_code == 401
    assert client.get("/admin/audit", auth=AUTH).status_code == 200


# ── AC 13: project page ─────────────────────────────────────────────────────
def test_project_page_lists_only_its_project_rows(client, db):
    a, b = _project(db, "A"), _project(db, "B")
    for action, type_, tid in (("project.alpha_only", "project", a.id), ("project.beta_only", "project", b.id),
                               ("destination.alpha_dest", "destination", a.id)):
        db.add(AuditLog(actor="x", action=action, target_type=type_, target_id=tid))
    db.commit()
    page = client.get(f"/admin/projects/{a.id}", auth=AUTH).text
    assert "project.alpha_only" in page
    assert "project.beta_only" not in page and "destination.alpha_dest" not in page


# ── AC 14: output encoding ──────────────────────────────────────────────────
def test_audit_page_escapes_names(client, db):
    evil = "<script>alert(1)</script>"
    client.post("/admin/bots/new", data={"name": evil, "bot_type": "ntfy"}, auth=AUTH)
    page = client.get("/admin/audit", auth=AUTH).text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    assert evil not in page


# ── AC 15: CSP ──────────────────────────────────────────────────────────────
def test_audit_page_needs_no_script_or_inline_style(client, db):
    _project(db)
    client.post("/admin/projects/new", data={"name": "q"}, auth=AUTH)
    r = client.get("/admin/audit", auth=AUTH)
    assert r.status_code == 200
    assert "<script" not in r.text and 'style="' not in r.text
    assert r.headers["content-security-policy"] == CSP


# ── AC 16: rows survive deletion ────────────────────────────────────────────
def test_rows_survive_deletion_of_actor_and_target(db, oauth):
    alice, bob = _user(db, "alice", role="admin"), _user(db, "bob", role="admin")
    assert _session_client(bob.id).post("/admin/bots/new", data={"name": "b", "bot_type": "ntfy"},
                                        follow_redirects=False).status_code == 303
    b = db.query(Bot).one()
    s = _session_client(alice.id)
    assert s.post(f"/admin/bots/{b.id}/delete", follow_redirects=False).status_code == 303
    assert s.post(f"/admin/users/{bob.id}/delete", follow_redirects=False).status_code == 303
    assert _rows(db)[0] == _row("bot.created", "bot", b.id, "b", actor="bob", actor_id=bob.id)
