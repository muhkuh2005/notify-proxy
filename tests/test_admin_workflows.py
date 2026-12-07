"""Admin UI workflows driven over HTTP.

Covers the Telegram @username / verification-bot flow, the post-create test
message for every bot type, re-testing a destination (self-heal, success,
failure redirect), per-type bot updates, event filters, Coolify sync, and the
non-admin view of a project page.

Same fixture pattern as tests/test_admin_routes.py: the ``db`` fixture hands
route handlers the *same* SQLite session the test holds (otherwise SQLite
deadlocks). Every notifier function admin.py calls is replaced by a recorder, so no
test touches the network and each test can assert what would have been sent.
Coolify is mocked at the HTTP transport with respx. Pending verification codes
are observed through ``app.services.verification``'s public functions.
"""
from datetime import timedelta
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from app import auth
from app.config import get_settings
from app.database import SessionLocal, get_db
from app.main import app
from app.models import AuditLog, Bot, Destination, DestinationType, Project, Setting, User
from app.services import verification

AUTH = ("admin", "test-password")
VBOT_KEY = "verification_bot_token"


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


class Recorder:
    """Records every stubbed notifier call; per-test results are configurable."""

    def __init__(self):
        self.calls: list[tuple[str, tuple]] = []
        self.send_result = True
        self.send_detail_result: tuple[bool, str | None] = (True, None)
        self.resolve_chat: dict[str, str] = {}  # @handle -> resolved id
        self.get_me_result: dict | None = None
        self.updates: list[dict] = []
        self.mm_channel: str | None = "mm-chan-id"

    def names(self) -> list[str]:
        return [n for n, _ in self.calls]

    def args(self, name: str) -> list[tuple]:
        return [a for n, a in self.calls if n == name]


@pytest.fixture(autouse=True)
def net(monkeypatch, override_settings):
    """Replace every network-facing call admin.py can make with a recorder."""
    rec = Recorder()

    def sender(name):
        async def _send(*a, **k):
            rec.calls.append((name, a))
            return rec.send_result
        return _send

    for mod in ("ntfy", "telegram", "mattermost", "slack", "discord", "email"):
        monkeypatch.setattr(f"app.notifiers.{mod}.send", sender(f"{mod}.send"))

    async def resolve_chat_id(token, handle):
        rec.calls.append(("telegram.resolve_chat_id", (token, handle)))
        return rec.resolve_chat.get(handle)

    async def send_detail(token, chat_id, text):
        rec.calls.append(("telegram.send_detail", (token, chat_id, text)))
        return rec.send_detail_result

    async def get_me(token):
        rec.calls.append(("telegram.get_me", (token,)))
        return rec.get_me_result

    async def get_updates(token):
        rec.calls.append(("telegram.get_updates", (token,)))
        return rec.updates

    async def resolve_channel_id(url, token, target, team):
        rec.calls.append(("mattermost.resolve_channel_id", (url, token, target, team)))
        return rec.mm_channel

    monkeypatch.setattr("app.notifiers.telegram.resolve_chat_id", resolve_chat_id)
    monkeypatch.setattr("app.notifiers.telegram.send_detail", send_detail)
    monkeypatch.setattr("app.notifiers.telegram.get_me", get_me)
    monkeypatch.setattr("app.notifiers.telegram.get_updates", get_updates)
    monkeypatch.setattr("app.notifiers.mattermost.resolve_channel_id", resolve_channel_id)
    # get_setting falls back to the env var of the same name; keep tests hermetic.
    env = {k: v for k, v in get_settings().env.items() if k != "VERIFICATION_BOT_TOKEN"}
    override_settings(verification_bot_token="", env=env)
    return rec


@pytest.fixture(autouse=True)
def clean(db):
    yield
    db.rollback()
    # Verification codes outlive the request (and their destination), and SQLite
    # hands the same destination id to the next test. Expire every code through
    # the public clock seam; the next lookup sweeps them all.
    later = verification.now_utc() + timedelta(minutes=11)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(verification, "now_utc", lambda: later)
        verification.get_by_dest(0)
    db.query(Destination).delete()
    db.query(Bot).delete()
    db.query(Project).delete()
    db.query(Setting).delete()
    db.query(AuditLog).delete()
    db.query(User).delete()
    db.commit()


@pytest.fixture
def client():
    return TestClient(app)


# ── Helpers ─────────────────────────────────────────────────────────────────
def _add(db, obj):
    db.add(obj)
    db.commit()
    db.refresh(obj)
    return obj


def _project(db, name="p", **kw):
    return _add(db, Project(name=name, **kw))


def _bot(db, name, bot_type, **kw):
    return _add(db, Bot(name=name, type=bot_type, **kw))


def _tg_bot(db, name="tg", token="bot-tok"):
    return _bot(db, name, DestinationType.telegram, telegram_bot_token=token)


def _tg_dest(db, project, bot, **kw):
    return _add(db, Destination(project_id=project.id, bot_id=bot.id if bot else None,
                                type=DestinationType.telegram, **kw))


def _set_vbot(db, token="vbot-tok"):
    _add(db, Setting(key=VBOT_KEY, value=token))


def _post(client, url, data=None):
    return client.post(url, data=data or {}, auth=AUTH, follow_redirects=False)


def _loc(r):
    return r.headers["location"]


def _query(r) -> dict[str, list[str]]:
    return parse_qs(urlparse(_loc(r)).query, keep_blank_values=True)


# ── Project page as a non-admin user ────────────────────────────────────────
def test_project_page_non_admin_sees_only_visible_dests_and_no_audit(client, db, monkeypatch):
    me = _add(db, User(provider="github", provider_sub="me", name="me", role="user", status="approved"))
    other = _add(db, User(provider="github", provider_sub="other", name="other", role="user", status="approved"))
    monkeypatch.setitem(app.dependency_overrides, auth.require_user, lambda: me)
    p = _project(db, "acl-proj")
    b = _bot(db, "acl-bot", DestinationType.ntfy, ntfy_url="https://n", visibility="global")
    _add(db, Destination(project_id=p.id, bot_id=b.id, type=DestinationType.ntfy,
                         ntfy_topic="mine-topic", owner_id=me.id))
    shared = _add(db, Destination(project_id=p.id, bot_id=b.id, type=DestinationType.ntfy,
                                  ntfy_topic="shared-topic", owner_id=other.id, visibility="global"))
    _add(db, Destination(project_id=p.id, bot_id=b.id, type=DestinationType.ntfy,
                         ntfy_topic="secret-topic", owner_id=other.id, visibility="private"))
    _add(db, AuditLog(actor="admin", action="project.token_regenerated", target_type="project", target_id=p.id,
                      target_name=p.name))

    r = client.get(f"/admin/projects/{p.id}")

    assert r.status_code == 200
    assert "mine-topic" in r.text
    assert "shared-topic" in r.text
    assert "secret-topic" not in r.text  # someone else's private destination is hidden
    assert "project.token_regenerated" not in r.text  # audit log is admin-only
    # the global destination of another user is visible but not editable
    assert f"/admin/destinations/{shared.id}/visibility" not in r.text


def test_project_page_admin_marks_destinations_editable(client, db):
    p = _project(db, "edit-proj")
    b = _bot(db, "edit-bot", DestinationType.ntfy, ntfy_url="https://n")
    d = _add(db, Destination(project_id=p.id, bot_id=b.id, type=DestinationType.ntfy, ntfy_topic="t"))
    r = client.get(f"/admin/projects/{p.id}", auth=AUTH)
    assert r.status_code == 200
    assert f"/admin/destinations/{d.id}/visibility" in r.text


# ── destination_add: required target per bot type ───────────────────────────
@pytest.mark.parametrize("bot_type,extra", [
    (DestinationType.telegram, {"telegram_bot_token": "x"}),
    (DestinationType.mattermost, {"mattermost_url": "https://mm", "mattermost_token": "t"}),
    (DestinationType.email, {"smtp_host": "smtp", "smtp_from": "a@b"}),
])
def test_destination_add_missing_target_400(client, db, net, bot_type, extra):
    p = _project(db)
    b = _bot(db, "b", bot_type, **extra)
    r = _post(client, f"/admin/projects/{p.id}/destinations/add",
              {"bot_id": b.id, "telegram_chat_id": " ", "mattermost_target": " ", "email_to": " "})
    assert r.status_code == 400
    assert db.query(Destination).count() == 0
    assert net.calls == []


# ── destination_add: Telegram ───────────────────────────────────────────────
def test_destination_add_telegram_numeric_sends_test_message(client, db, net):
    p = _project(db)
    b = _tg_bot(db)
    r = _post(client, f"/admin/projects/{p.id}/destinations/add", {"bot_id": b.id, "telegram_chat_id": " 12345 "})
    assert r.status_code == 303
    assert _loc(r) == f"/admin/projects/{p.id}?saved=1"
    d = db.query(Destination).one()
    assert d.telegram_chat_id == "12345"
    assert d.telegram_chat_label is None
    assert d.last_test_ok is True
    assert net.names() == ["telegram.send_detail"]  # numeric id: no resolve
    assert net.args("telegram.send_detail")[0][:2] == ("bot-tok", "12345")


def test_destination_add_telegram_username_resolved(client, db, net):
    net.resolve_chat["@alice"] = "777"
    p = _project(db)
    b = _tg_bot(db)
    r = _post(client, f"/admin/projects/{p.id}/destinations/add", {"bot_id": b.id, "telegram_chat_id": "@alice"})
    assert r.status_code == 303
    assert _loc(r) == f"/admin/projects/{p.id}?saved=1"
    d = db.query(Destination).one()
    assert (d.telegram_chat_id, d.telegram_chat_label) == ("777", "@alice")
    assert d.enabled is True and d.last_test_ok is True
    assert net.args("telegram.send_detail")[0][1] == "777"


def test_destination_add_telegram_username_from_db_cache(client, db, net):
    p = _project(db)
    b = _tg_bot(db)
    _tg_dest(db, p, b, telegram_chat_id="555", telegram_chat_label="@bob")
    r = _post(client, f"/admin/projects/{p.id}/destinations/add", {"bot_id": b.id, "telegram_chat_id": "@bob"})
    assert r.status_code == 303
    new = db.query(Destination).order_by(Destination.id.desc()).first()
    assert (new.telegram_chat_id, new.telegram_chat_label) == ("555", "@bob")
    assert net.args("telegram.send_detail")[0][1] == "555"


def test_destination_add_telegram_unresolvable_without_vbot_400(client, db, net, monkeypatch):
    created = []
    real_create = verification.create
    monkeypatch.setattr(verification, "create", lambda *a: created.append(a) or real_create(*a))
    p = _project(db)
    b = _tg_bot(db)
    r = _post(client, f"/admin/projects/{p.id}/destinations/add", {"bot_id": b.id, "telegram_chat_id": "@ghost"})
    assert r.status_code == 400
    assert "Verification bot not configured" in r.json()["detail"]
    assert db.query(Destination).count() == 0
    assert created == []  # no verification code started


def test_destination_add_telegram_unresolvable_starts_verification(client, db, net):
    _set_vbot(db)
    p = _project(db)
    b = _tg_bot(db)
    r = _post(client, f"/admin/projects/{p.id}/destinations/add", {"bot_id": b.id, "telegram_chat_id": "@ghost"})
    assert r.status_code == 303
    d = db.query(Destination).one()
    assert d.enabled is False
    assert d.telegram_chat_id is None
    assert d.telegram_chat_label == "@ghost"
    assert urlparse(_loc(r)).path == f"/admin/destinations/{d.id}/verify"
    code = _query(r)["code"][0]
    pending_code, entry = verification.get_by_dest(d.id)
    assert pending_code == code
    assert entry["label"] == "@ghost"
    assert "telegram.send_detail" not in net.names()  # nothing to test against yet


def test_destination_add_telegram_without_bot_token_skips_test(client, db, net):
    p = _project(db)
    b = _bot(db, "tokenless", DestinationType.telegram)
    r = _post(client, f"/admin/projects/{p.id}/destinations/add", {"bot_id": b.id, "telegram_chat_id": "@later"})
    assert r.status_code == 303
    assert _loc(r) == f"/admin/projects/{p.id}?saved=1"
    d = db.query(Destination).one()
    assert d.telegram_chat_id == "@later"  # kept raw, resolved later on retest
    assert d.last_test_ok is None
    assert net.calls == []


# ── destination_add: Mattermost / Slack / Discord / Email test message ──────
def _mm_bot(db):
    return _bot(db, "mm", DestinationType.mattermost, mattermost_url="https://mm",
                mattermost_token="mm-tok", mattermost_team="team")


def test_destination_add_mattermost_resolves_and_tests(client, db, net):
    p = _project(db)
    b = _mm_bot(db)
    r = _post(client, f"/admin/projects/{p.id}/destinations/add", {"bot_id": b.id, "mattermost_target": " @carol "})
    assert r.status_code == 303
    assert _loc(r) == f"/admin/projects/{p.id}?saved=1"
    d = db.query(Destination).one()
    assert d.mattermost_target == "@carol"
    assert d.mattermost_channel_id == "mm-chan-id"
    assert d.last_test_ok is True
    assert net.args("mattermost.resolve_channel_id") == [("https://mm", "mm-tok", "@carol", "team")]
    assert net.args("mattermost.send")[0][:3] == ("https://mm", "mm-tok", "mm-chan-id")


def test_destination_add_mattermost_unresolvable_400(client, db, net):
    net.mm_channel = None
    p = _project(db)
    b = _mm_bot(db)
    r = _post(client, f"/admin/projects/{p.id}/destinations/add", {"bot_id": b.id, "mattermost_target": "nope"})
    assert r.status_code == 400
    assert "Could not resolve Mattermost target" in r.json()["detail"]
    assert db.query(Destination).count() == 0
    assert "mattermost.send" not in net.names()


@pytest.mark.parametrize("send_ok", [True, False])
@pytest.mark.parametrize("bot_type,bot_kw,form,call", [
    (DestinationType.slack, {"slack_url": "https://hooks.slack/x"}, {}, "slack.send"),
    (DestinationType.discord, {"discord_url": "https://discord/x"}, {}, "discord.send"),
    (DestinationType.email,
     {"smtp_host": "smtp.x", "smtp_port": 2525, "smtp_user": "u", "smtp_password": "pw",
      "smtp_from": "from@x", "smtp_use_tls": False},
     {"email_to": " to@x "}, "email.send"),
])
def test_destination_add_records_test_result(client, db, net, send_ok, bot_type, bot_kw, form, call):
    net.send_result = send_ok
    p = _project(db)
    b = _bot(db, "b", bot_type, **bot_kw)
    r = _post(client, f"/admin/projects/{p.id}/destinations/add", {"bot_id": b.id, **form})
    assert r.status_code == 303
    assert _loc(r) == f"/admin/projects/{p.id}?saved=1"
    d = db.query(Destination).one()
    assert d.last_test_ok is send_ok
    assert net.names() == [call]


def test_destination_add_email_passes_smtp_settings(client, db, net):
    p = _project(db)
    b = _bot(db, "mail", DestinationType.email, smtp_host="smtp.x", smtp_port=2525, smtp_user="u",
             smtp_password="pw", smtp_from="from@x", smtp_use_tls=False)
    _post(client, f"/admin/projects/{p.id}/destinations/add", {"bot_id": b.id, "email_to": "to@x"})
    args = net.args("email.send")[0]
    assert args[:7] == ("smtp.x", 2525, "u", "pw", "from@x", False, "to@x")
    assert db.query(Destination).one().email_to == "to@x"


def test_destination_add_slack_test_message_uses_mrkdwn(client, db, net):
    # Slack renders *bold*; Markdown's **bold** would show the asterisks.
    p = _project(db)
    b = _bot(db, "b", DestinationType.slack, slack_url="https://hooks.slack/x")
    _post(client, f"/admin/projects/{p.id}/destinations/add", {"bot_id": b.id})
    text = net.args("slack.send")[0][1]
    assert "*notify-proxy*" in text and "**" not in text


@pytest.mark.parametrize("bot_type", [DestinationType.slack, DestinationType.discord])
def test_destination_add_webhook_bot_without_url_is_not_tested(client, db, net, bot_type):
    p = _project(db)
    b = _bot(db, "b", bot_type)
    r = _post(client, f"/admin/projects/{p.id}/destinations/add", {"bot_id": b.id})
    assert r.status_code == 303
    assert db.query(Destination).one().last_test_ok is None
    assert net.calls == []


def test_destination_add_email_bot_without_smtp_is_not_tested(client, db, net):
    p = _project(db)
    b = _bot(db, "mail", DestinationType.email)
    r = _post(client, f"/admin/projects/{p.id}/destinations/add", {"bot_id": b.id, "email_to": "to@x"})
    assert r.status_code == 303
    assert db.query(Destination).one().last_test_ok is None
    assert net.calls == []


# ── Re-test a destination (/test) ──────────────────────────────────────────
def test_destination_test_success(client, db, net):
    p = _project(db)
    d = _tg_dest(db, p, _tg_bot(db), telegram_chat_id="42")
    r = _post(client, f"/admin/destinations/{d.id}/test")
    assert r.status_code == 303
    assert _loc(r) == f"/admin/projects/{p.id}?saved=1"
    db.refresh(d)
    assert d.last_test_ok is True
    assert net.names() == ["telegram.send_detail"]


def test_destination_test_failure_redirects_with_bot_and_error(client, db, net):
    net.send_detail_result = (False, "Forbidden: bot was blocked by the user")
    net.get_me_result = {"username": "my_bot"}
    p = _project(db)
    d = _tg_dest(db, p, _tg_bot(db), telegram_chat_id="42", last_test_ok=True)
    r = _post(client, f"/admin/destinations/{d.id}/test")
    assert r.status_code == 303
    assert urlparse(_loc(r)).path == f"/admin/projects/{p.id}"
    assert "tg_error=Forbidden%3A%20bot%20was%20blocked%20by%20the%20user" in _loc(r)
    q = _query(r)
    assert q["start_bot"] == ["my_bot"]
    assert q["dest"] == [str(d.id)]
    assert q["tg_error"] == ["Forbidden: bot was blocked by the user"]
    db.refresh(d)
    assert d.last_test_ok is False


def test_destination_test_failure_without_bot_info_or_error(client, db, net):
    net.send_detail_result = (False, None)
    net.get_me_result = None
    p = _project(db)
    d = _tg_dest(db, p, _tg_bot(db), telegram_chat_id="42")
    r = _post(client, f"/admin/destinations/{d.id}/test")
    q = _query(r)
    assert q["start_bot"] == [""]
    assert q["tg_error"] == [""]
    db.refresh(d)
    assert d.last_test_ok is False


def test_destination_test_self_heals_stale_username(client, db, net):
    """A raw "@name" chat id is re-resolved and both fields are fixed up."""
    net.resolve_chat["@dave"] = "999"
    p = _project(db)
    d = _tg_dest(db, p, _tg_bot(db), telegram_chat_id="@dave")
    r = _post(client, f"/admin/destinations/{d.id}/test")
    assert _loc(r) == f"/admin/projects/{p.id}?saved=1"
    db.refresh(d)
    assert (d.telegram_chat_id, d.telegram_chat_label) == ("999", "@dave")
    assert net.args("telegram.resolve_chat_id") == [("bot-tok", "@dave")]
    assert net.args("telegram.send_detail")[0][1] == "999"


def test_destination_test_label_unresolved_keeps_chat_id(client, db, net):
    p = _project(db)
    d = _tg_dest(db, p, _tg_bot(db), telegram_chat_id="123", telegram_chat_label="@eve")
    _post(client, f"/admin/destinations/{d.id}/test")
    db.refresh(d)
    assert (d.telegram_chat_id, d.telegram_chat_label) == ("123", "@eve")
    assert net.names() == ["telegram.resolve_chat_id", "telegram.send_detail"]


@pytest.mark.parametrize("with_bot,token,chat", [
    (False, None, "1"),
    (True, None, "1"),
    (True, "tok", None),
])
def test_destination_test_without_bot_token_or_chat_400(client, db, net, with_bot, token, chat):
    p = _project(db)
    bot = _bot(db, "b", DestinationType.telegram, telegram_bot_token=token) if with_bot else None
    d = _tg_dest(db, p, bot, telegram_chat_id=chat)
    r = _post(client, f"/admin/destinations/{d.id}/test")
    assert r.status_code == 400
    assert net.calls == []


# ── toggle ──────────────────────────────────────────────────────────────────
def test_toggle_enable_telegram_sends_test(client, db, net):
    p = _project(db)
    d = _tg_dest(db, p, _tg_bot(db), telegram_chat_id="42", enabled=False)
    r = _post(client, f"/admin/destinations/{d.id}/toggle")
    assert _loc(r) == f"/admin/projects/{p.id}?saved=1"
    db.refresh(d)
    assert d.enabled is True and d.last_test_ok is True
    assert net.names() == ["telegram.send_detail"]


def test_toggle_disable_telegram_sends_nothing(client, db, net):
    p = _project(db)
    d = _tg_dest(db, p, _tg_bot(db), telegram_chat_id="42", enabled=True)
    r = _post(client, f"/admin/destinations/{d.id}/toggle")
    assert _loc(r) == f"/admin/projects/{p.id}"
    db.refresh(d)
    assert d.enabled is False
    assert net.calls == []


def test_toggle_enable_unverified_telegram_sends_nothing(client, db, net):
    p = _project(db)
    d = _tg_dest(db, p, _tg_bot(db), telegram_chat_id=None, enabled=False)
    r = _post(client, f"/admin/destinations/{d.id}/toggle")
    assert _loc(r) == f"/admin/projects/{p.id}"
    db.refresh(d)
    assert d.enabled is True
    assert net.calls == []


# ── destination event filter ────────────────────────────────────────────────
def test_destination_set_events(client, db):
    p = _project(db)
    d = _tg_dest(db, p, None, telegram_chat_id="1")
    r = _post(client, f"/admin/destinations/{d.id}/events", {"event_filter": "deployment,server"})
    assert r.status_code == 303
    assert _loc(r) == f"/admin/projects/{p.id}"
    db.refresh(d)
    assert d.event_filter == "deployment,server"

    _post(client, f"/admin/destinations/{d.id}/events", {"event_filter": "inherit"})
    db.refresh(d)
    assert d.event_filter is None


def test_destination_set_events_invalid_400(client, db):
    p = _project(db)
    d = _tg_dest(db, p, None, telegram_chat_id="1", event_filter="deployment")
    r = _post(client, f"/admin/destinations/{d.id}/events", {"event_filter": "scheduled_task"})
    assert r.status_code == 400
    db.refresh(d)
    assert d.event_filter == "deployment"


def test_destination_set_filter_invalid_should_be_400(db):
    p = _project(db)
    d = _tg_dest(db, p, None, telegram_chat_id="1")
    c = TestClient(app, raise_server_exceptions=False)
    r = c.post(f"/admin/destinations/{d.id}/filter", data={"filter_mode": "bogus"},
               auth=AUTH, follow_redirects=False)
    assert r.status_code == 400


# ── project event filter / delete / unset-default 404s ──────────────────────
def test_project_set_events(client, db):
    p = _project(db)
    r = _post(client, f"/admin/projects/{p.id}/events", {"event_filter": "deployment"})
    assert r.status_code == 303
    assert _loc(r) == f"/admin/projects/{p.id}?saved=1"
    db.refresh(p)
    assert p.event_filter == "deployment"


@pytest.mark.parametrize("value", ["inherit", "nonsense"])
def test_project_set_events_invalid_400(client, db, value):
    p = _project(db)
    r = _post(client, f"/admin/projects/{p.id}/events", {"event_filter": value})
    assert r.status_code == 400
    db.refresh(p)
    assert p.event_filter == "all"


@pytest.mark.parametrize("path,data", [
    ("events", {"event_filter": "all"}),
    ("delete", None),
    ("unset-default", None),
])
def test_project_routes_missing_404(client, db, path, data):
    r = _post(client, f"/admin/projects/999999/{path}", data)
    assert r.status_code == 404


# ── sync-coolify (configured) ───────────────────────────────────────────────
COOLIFY = "https://cf.example.test"


def test_sync_coolify_configured_reports_created_and_updated(client, db, override_settings):
    override_settings(coolify_base_url=COOLIFY, coolify_token="cf-tok")
    _project(db, "c")  # known by name only -> gets its Coolify uuid (updated)
    _project(db, "d (server)", coolify_server_uuid="s-d")  # already linked (skipped)

    with respx.mock:
        respx.get(f"{COOLIFY}/api/v1/applications").mock(return_value=httpx.Response(200, json=[
            {"uuid": "a-a", "name": "a"}, {"uuid": "a-b", "name": "b"}, {"uuid": "a-c", "name": "c"},
        ]))
        respx.get(f"{COOLIFY}/api/v1/servers").mock(return_value=httpx.Response(200, json=[
            {"uuid": "s-d", "name": "d"},
        ]))
        respx.get(f"{COOLIFY}/api/v1/projects").mock(return_value=httpx.Response(200, json=[]))
        r = _post(client, "/admin/sync-coolify")

    assert r.status_code == 303
    assert _loc(r) == "/admin?synced=3"  # 2 created + 1 updated; skipped is not counted
    db.expire_all()
    synced = db.query(Project).filter(Project.name.in_(["a", "b", "c", "d (server)"]))
    assert {p.name: p.coolify_uuid for p in synced} == {
        "a": "a-a", "b": "a-b", "c": "a-c", "d (server)": None,
    }


# ── settings ────────────────────────────────────────────────────────────────
def test_settings_page_shows_verification_bot(client, db, net):
    _set_vbot(db, "vtok")
    net.get_me_result = {"username": "verify_bot", "first_name": "Verifier"}
    r = client.get("/admin/settings", auth=AUTH)
    assert r.status_code == 200
    assert "@verify_bot" in r.text
    assert net.args("telegram.get_me") == [("vtok",)]


def test_settings_page_without_token_does_not_call_telegram(client, db, net):
    r = client.get("/admin/settings", auth=AUTH)
    assert r.status_code == 200
    assert net.calls == []


def test_settings_save_blank_keeps_existing_token(client, db):
    _set_vbot(db, "keep-me")
    r = _post(client, "/admin/settings", {"verification_bot_token": "   "})
    assert _loc(r) == "/admin/settings?saved=1"
    db.expire_all()
    assert db.query(Setting).filter(Setting.key == VBOT_KEY).one().value == "keep-me"


# ── bot_update per type ─────────────────────────────────────────────────────
def test_bot_update_telegram_token(client, db):
    b = _tg_bot(db, token="old")
    _post(client, f"/admin/bots/{b.id}", {"name": "tg2", "telegram_bot_token": ""})
    db.refresh(b)
    assert (b.name, b.telegram_bot_token) == ("tg2", "old")
    _post(client, f"/admin/bots/{b.id}", {"name": "tg2", "telegram_bot_token": "new"})
    db.refresh(b)
    assert b.telegram_bot_token == "new"


def test_bot_update_ntfy_token(client, db):
    b = _bot(db, "n", DestinationType.ntfy, ntfy_url="https://n", ntfy_token="old")
    _post(client, f"/admin/bots/{b.id}", {"name": "n"})
    db.refresh(b)
    assert (b.ntfy_url, b.ntfy_token) == ("https://n", "old")
    _post(client, f"/admin/bots/{b.id}", {"name": "n", "ntfy_token": "new"})
    db.refresh(b)
    assert b.ntfy_token == "new"


def test_bot_update_mattermost(client, db):
    b = _mm_bot(db)
    _post(client, f"/admin/bots/{b.id}", {"name": "mm"})
    db.refresh(b)
    assert (b.mattermost_url, b.mattermost_team, b.mattermost_token) == ("https://mm", "team", "mm-tok")
    _post(client, f"/admin/bots/{b.id}", {"name": "mm", "mattermost_url": "https://mm2",
                                          "mattermost_team": "t2", "mattermost_token": "tok2"})
    db.refresh(b)
    assert (b.mattermost_url, b.mattermost_team, b.mattermost_token) == ("https://mm2", "t2", "tok2")


@pytest.mark.parametrize("bot_type,field", [
    (DestinationType.slack, "slack_url"),
    (DestinationType.discord, "discord_url"),
])
def test_bot_update_webhook_url(client, db, bot_type, field):
    b = _bot(db, "w", bot_type, **{field: "https://old"})
    _post(client, f"/admin/bots/{b.id}", {"name": "w"})
    db.refresh(b)
    assert getattr(b, field) == "https://old"
    _post(client, f"/admin/bots/{b.id}", {"name": "w", field: "https://new"})
    db.refresh(b)
    assert getattr(b, field) == "https://new"


def test_bot_update_email(client, db):
    b = _bot(db, "mail", DestinationType.email, smtp_host="h", smtp_port=25, smtp_user="u",
             smtp_password="pw", smtp_from="f@x", smtp_use_tls=True)
    # blanks keep values; non-numeric port is ignored; tls switched off
    _post(client, f"/admin/bots/{b.id}", {"name": "mail", "smtp_port": "abc", "smtp_use_tls": "false"})
    db.refresh(b)
    assert (b.smtp_host, b.smtp_port, b.smtp_user, b.smtp_password, b.smtp_from) == ("h", 25, "u", "pw", "f@x")
    assert b.smtp_use_tls is False
    _post(client, f"/admin/bots/{b.id}", {"name": "mail", "smtp_host": "h2", "smtp_port": " 587 ",
                                          "smtp_user": "u2", "smtp_password": "pw2", "smtp_from": "g@x"})
    db.refresh(b)
    assert (b.smtp_host, b.smtp_port, b.smtp_user, b.smtp_password, b.smtp_from) == ("h2", 587, "u2", "pw2", "g@x")
    assert b.smtp_use_tls is True


# ── verification page / start / poll ───────────────────────────────────────
def _pending_dest(db, bot_token="bot-tok", label="@frank"):
    p = _project(db)
    bot = _bot(db, "tgv", DestinationType.telegram, telegram_bot_token=bot_token)
    d = _tg_dest(db, p, bot, telegram_chat_id=None, telegram_chat_label=label, enabled=False)
    return p, d


def test_verify_page_with_verification_bot(client, db, net):
    _set_vbot(db, "vtok")
    net.get_me_result = {"username": "verify_bot"}
    _, d = _pending_dest(db)
    r = client.get(f"/admin/destinations/{d.id}/verify?code=ABC123&not_found=1", auth=AUTH)
    assert r.status_code == 200
    assert "t.me/verify_bot?start=ABC123" in r.text
    assert "Code noch nicht gefunden" in r.text
    assert "@frank" in r.text
    assert net.args("telegram.get_me") == [("vtok",)]


def test_verify_page_without_verification_bot(client, db, net):
    _, d = _pending_dest(db)
    r = client.get(f"/admin/destinations/{d.id}/verify?code=ABC123", auth=AUTH)
    assert r.status_code == 200
    assert "t.me/" not in r.text
    assert "Code noch nicht gefunden" not in r.text
    assert "tgv" in r.text  # falls back to the bot's name
    assert net.calls == []


def test_verify_start_requires_verification_bot(client, db):
    _, d = _pending_dest(db)
    r = client.get(f"/admin/destinations/{d.id}/verify-start", auth=AUTH, follow_redirects=False)
    assert r.status_code == 400
    assert verification.get_by_dest(d.id) is None


def test_verify_start_creates_then_reuses_code(client, db):
    _set_vbot(db)
    _, d = _pending_dest(db)
    r1 = client.get(f"/admin/destinations/{d.id}/verify-start", auth=AUTH, follow_redirects=False)
    assert r1.status_code == 303
    assert urlparse(_loc(r1)).path == f"/admin/destinations/{d.id}/verify"
    code = _query(r1)["code"][0]
    assert verification.get_by_dest(d.id)[1]["label"] == "@frank"
    r2 = client.get(f"/admin/destinations/{d.id}/verify-start", auth=AUTH, follow_redirects=False)
    assert _query(r2)["code"] == [code]
    assert verification.get_by_dest(d.id)[0] == code


def test_verify_start_missing_dest_404(client, db):
    r = client.get("/admin/destinations/999999/verify-start", auth=AUTH, follow_redirects=False)
    assert r.status_code == 404


def test_verify_poll_wrong_code_redirects_to_project(client, db, net):
    _set_vbot(db)
    p, d = _pending_dest(db)
    verification.create(d.id, "@frank")
    r = _post(client, f"/admin/destinations/{d.id}/verify-poll", {"code": "WRONG1"})
    assert _loc(r) == f"/admin/projects/{p.id}"
    assert net.calls == []
    db.refresh(d)
    assert d.enabled is False


def test_verify_poll_without_pending_code_redirects_to_project(client, db, net):
    p, d = _pending_dest(db)
    r = _post(client, f"/admin/destinations/{d.id}/verify-poll", {"code": "ABC123"})
    assert _loc(r) == f"/admin/projects/{p.id}"
    assert net.calls == []


def test_verify_poll_code_not_yet_received(client, db, net):
    _set_vbot(db, "vtok")
    _, d = _pending_dest(db)
    code = verification.create(d.id, "@frank")
    net.updates = [{"message": {"text": "hello", "chat": {"id": 1}}}, {"edited_message": {}}]
    r = _post(client, f"/admin/destinations/{d.id}/verify-poll", {"code": code})
    assert _loc(r) == f"/admin/destinations/{d.id}/verify?code={code}&not_found=1"
    assert net.args("telegram.get_updates") == [("vtok",)]
    db.refresh(d)
    assert d.enabled is False and d.telegram_chat_id is None
    assert verification.get_by_dest(d.id)[0] == code  # still waiting


def test_verify_poll_match_binds_chat_and_tests(client, db, net):
    _set_vbot(db, "vtok")
    p, d = _pending_dest(db)
    code = verification.create(d.id, "@frank")
    net.updates = [
        {"message": {"text": "unrelated", "chat": {"id": 1}}},
        {"message": {"text": f"/start {code.lower()}", "chat": {"id": 4242}}},  # case-insensitive
    ]
    r = _post(client, f"/admin/destinations/{d.id}/verify-poll", {"code": code})
    assert _loc(r) == f"/admin/projects/{p.id}?saved=1"
    db.refresh(d)
    assert d.telegram_chat_id == "4242"
    assert d.enabled is True and d.last_test_ok is True
    assert verification.get_by_dest(d.id) is None  # code consumed
    assert net.args("telegram.send_detail")[0][:2] == ("bot-tok", "4242")


def test_verify_poll_match_via_channel_post_without_bot_token(client, db, net):
    _set_vbot(db)
    p, d = _pending_dest(db, bot_token=None)
    code = verification.create(d.id, "@frank")
    net.updates = [{"channel_post": {"text": f"code {code}", "chat": {"id": -100123}}}]
    r = _post(client, f"/admin/destinations/{d.id}/verify-poll", {"code": code})
    assert _loc(r) == f"/admin/projects/{p.id}?saved=1"
    db.refresh(d)
    assert d.telegram_chat_id == "-100123"
    assert d.enabled is True
    assert d.last_test_ok is None  # no notification bot token -> no test message
    assert "telegram.send_detail" not in net.names()
    assert verification.get_by_dest(d.id) is None  # code consumed
