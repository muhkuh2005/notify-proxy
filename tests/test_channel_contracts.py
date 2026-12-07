"""Per-channel message contracts.

Realistic Coolify payloads (tests/fixtures/coolify/*.json, shaped like the
``toWebhook()`` arrays of Coolify v4) go through the real webhook endpoints.
The tests then check the request each channel would actually receive: the
HTTP body for Telegram, ntfy, Mattermost, Slack and Discord (via respx) and
the email message handed to smtplib.
"""
import json
import re
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from app.database import SessionLocal, get_db
from app.main import app
from app.models import Bot, Destination, DestinationType, Project
from app.routes import webhook

FIXTURES = Path(__file__).parent / "fixtures" / "coolify"

TG_TOKEN = "123456:contract-token"
TG_URL = f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage"
NTFY_URL = "https://ntfy.example.com"
MM_URL = "https://mm.example.com"
SLACK_URL = "https://hooks.slack.example.com/services/T0/B0/xyz"
DISCORD_URL = "https://discord.example.com/api/webhooks/1/abc"

PROJECT = "shop-api"
APP_UUID = "app-uuid-shop-api"
SERVER_UUID = "srv-uuid-0001"
COOLIFY_TOKEN = "test-incoming-token"
DEP_URL = "https://coolify.example.com/project/p1/environment/e1/application/app-uuid-shop-api/deployment/"


# What each fixture must produce: a name that identifies the source, the link
# the message points to, the Coolify message text, whether it is an error, and
# the ntfy click target.
EXPECTED = {
    "deployment_success": {
        "title": "✅ Webshop — shop-api: success",
        "name": "Webshop — shop-api",
        "link": DEP_URL + "dep-uuid-0001",
        "message": "New version successfully deployed",
        "error": False,
        "click": "https://shop.example.com",
        "extra": ["Env: production"],
    },
    "deployment_failed": {
        "title": "❌ Webshop — shop-api: failed",
        "name": "Webshop — shop-api",
        "link": DEP_URL + "dep-uuid-0002",
        "message": "Deployment failed",
        "error": True,
        "click": "https://staging.shop.example.com",
        "extra": ["Env: staging"],
    },
    "task_failed": {
        "name": PROJECT,
        "link": "https://coolify.example.com/project/p1/environment/e1/application/app-uuid-shop-api/tasks/task-uuid-0001",
        "message": "Scheduled task failed",
        "error": True,
        "click": "https://coolify.example.com/project/p1/environment/e1/application/app-uuid-shop-api/tasks/task-uuid-0001",
        "extra": [],
    },
    "backup_success": {
        "name": PROJECT,
        "link": "https://coolify.example.com/project/p1/environment/e1/database/db-uuid-0001",
        "message": "Database backup successful",
        "error": False,
        "click": "https://coolify.example.com/project/p1/environment/e1/database/db-uuid-0001",
        "extra": [],
    },
    "docker_cleanup_success": {
        "name": "worker-1",
        "link": "https://coolify.example.com/server/srv-uuid-0001",
        "message": "Docker cleanup job succeeded",
        "error": False,
        "click": "https://coolify.example.com/server/srv-uuid-0001",
        "extra": [],
    },
    "high_disk_usage": {
        "name": "worker-1",
        "link": "https://coolify.example.com/server/srv-uuid-0001",
        "message": "High disk usage detected",
        "error": True,
        "click": "https://coolify.example.com/server/srv-uuid-0001",
        "extra": [],
    },
    "generic": {
        "title": "✅ billing-worker: finished",
        "name": "billing-worker",
        "link": "https://billing.example.com",
        "message": "Nightly sync completed",
        "error": False,
        "click": "https://billing.example.com",
        "extra": [],
    },
}
COOLIFY_EVENTS = [name for name in EXPECTED if name != "generic"]

HTML_TAG = re.compile(r"</?[a-zA-Z][^>]*>")


def _load(name: str) -> dict:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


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
        # Remove only what this module created.
        proj = s.query(Project).filter(Project.name == PROJECT).first()
        if proj:
            s.delete(proj)  # cascades to its destinations
        s.query(Bot).filter(Bot.name.like("c-%")).delete(synchronize_session=False)
        s.commit()
        s.close()


@pytest.fixture(autouse=True)
def offline(monkeypatch, override_settings):
    # deployment_uuid would trigger a Coolify API lookup; no version line here.
    async def no_info(_uuid):
        return None
    monkeypatch.setattr(webhook.coolify_sync, "get_deployment_info", no_info)
    override_settings(coolify_incoming_token=COOLIFY_TOKEN)


class _FakeSMTP:
    sent: list = []

    def __init__(self, host, port, timeout=None):
        self.host, self.port = host, port

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def starttls(self):
        pass

    def login(self, user, password):
        pass

    def send_message(self, msg):
        _FakeSMTP.sent.append(msg)


@pytest.fixture
def smtp(monkeypatch):
    _FakeSMTP.sent = []
    monkeypatch.setattr("smtplib.SMTP", _FakeSMTP)
    return _FakeSMTP.sent


@pytest.fixture
def project(db):
    """One project wired to one destination per channel. It matches the
    fixtures by application UUID, by server UUID and as the default project."""
    # backup_success reaches this project only as the default one.
    db.query(Project).update({Project.is_default: False})
    p = Project(name=PROJECT, coolify_uuid=APP_UUID, coolify_server_uuid=SERVER_UUID, is_default=True)
    db.add(p)
    db.commit()
    db.refresh(p)
    bots = {
        DestinationType.telegram: Bot(name="c-tg", type=DestinationType.telegram, telegram_bot_token=TG_TOKEN),
        DestinationType.ntfy: Bot(name="c-ntfy", type=DestinationType.ntfy, ntfy_url=NTFY_URL),
        DestinationType.mattermost: Bot(name="c-mm", type=DestinationType.mattermost,
                                        mattermost_url=MM_URL, mattermost_token="mm-token"),
        DestinationType.slack: Bot(name="c-slack", type=DestinationType.slack, slack_url=SLACK_URL),
        DestinationType.discord: Bot(name="c-discord", type=DestinationType.discord, discord_url=DISCORD_URL),
        DestinationType.email: Bot(name="c-mail", type=DestinationType.email, smtp_host="smtp.example.com",
                                   smtp_port=587, smtp_from="notify@example.com", smtp_use_tls=False),
    }
    db.add_all(bots.values())
    db.commit()
    targets = {
        DestinationType.telegram: {"telegram_chat_id": "-100123"},
        DestinationType.ntfy: {"ntfy_topic": "deploys"},
        DestinationType.mattermost: {"mattermost_channel_id": "a" * 26},
        DestinationType.slack: {},
        DestinationType.discord: {},
        DestinationType.email: {"email_to": "ops@example.com"},
    }
    for dtype, bot in bots.items():
        db.add(Destination(project_id=p.id, bot_id=bot.id, type=dtype, **targets[dtype]))
    db.commit()
    db.refresh(p)
    return p


def _post(project, name: str, *, coolify: bool) -> dict:
    """Post fixture ``name`` to the real endpoint; return the captured bodies."""
    payload = _load(name)
    dispatched = []
    real_dispatch = webhook._dispatch

    async def spy(*args, **kwargs):
        dispatched.append(await real_dispatch(*args, **kwargs))
        return dispatched[-1]

    url = f"/webhook/coolify/{COOLIFY_TOKEN}" if coolify else f"/webhook/{project.token}"
    with respx.mock(assert_all_called=True) as mock:
        routes = {
            "telegram": mock.post(TG_URL).mock(return_value=httpx.Response(200, json={"ok": True})),
            "ntfy": mock.post(NTFY_URL).mock(return_value=httpx.Response(200)),
            "mattermost": mock.post(f"{MM_URL}/api/v4/posts").mock(return_value=httpx.Response(201)),
            "slack": mock.post(SLACK_URL).mock(return_value=httpx.Response(200, text="ok")),
            "discord": mock.post(DISCORD_URL).mock(return_value=httpx.Response(204)),
        }
        # TestClient runs the background dispatch before post() returns, so the
        # spy holds _dispatch's per-destination results by then.
        with patch.object(webhook, "_dispatch", spy):
            resp = TestClient(app).post(url, json=payload)
    assert resp.status_code == 200, resp.text
    assert resp.json()["queued"] is True, resp.text
    assert len(dispatched) == 1
    results = dispatched[0]
    assert len(results) == 6 and all(r["ok"] for r in results), results
    captured = {}
    for channel, route in routes.items():
        assert route.call_count == 1, channel
        request = route.calls.last.request
        captured[channel] = {"json": json.loads(request.content), "headers": request.headers}
    return captured


@pytest.fixture
def send(project, smtp):
    def _send(name: str, *, coolify: bool = True) -> dict:
        captured = _post(project, name, coolify=coolify)
        assert len(smtp) == 1
        captured["email"] = smtp.pop()
        return captured
    return _send


def _common_text(text: str, exp: dict) -> None:
    assert exp["name"] in text
    assert exp["message"] in text
    for line in exp["extra"]:
        assert line in text


# ── Telegram: HTML with parse_mode ──────────────────────────────────────────
@pytest.mark.parametrize("name", COOLIFY_EVENTS)
def test_telegram_sends_html(send, name):
    exp = EXPECTED[name]
    sent = send(name)["telegram"]["json"]
    assert sent["chat_id"] == "-100123"
    assert sent["parse_mode"] == "HTML"
    assert sent["disable_web_page_preview"] is True
    text = sent["text"]
    _common_text(text, exp)
    assert f'<a href="{exp["link"]}">' in text
    assert "<b>" in text and "</b>" in text
    # Only tags Telegram's HTML mode supports, and no Markdown leftovers.
    assert set(re.findall(r"</?([a-zA-Z]+)", text)) <= {"b", "code", "a"}
    assert "**" not in text


# ── ntfy: JSON publish with title/message/priority/tags/click/markdown ──────
@pytest.mark.parametrize("name", COOLIFY_EVENTS)
def test_ntfy_json_publish(send, name):
    exp = EXPECTED[name]
    sent = send(name)["ntfy"]["json"]
    assert sent["topic"] == "deploys"
    assert sent["title"] and not HTML_TAG.search(sent["title"])
    if "title" in exp:
        assert sent["title"] == exp["title"]
    _common_text(sent["message"], exp)
    assert not HTML_TAG.search(sent["message"])
    assert f"]({exp['link']})" in sent["message"]
    assert sent["priority"] == (4 if exp["error"] else 3)
    assert sent["tags"] == (["rotating_light"] if exp["error"] else ["white_check_mark"])
    assert sent["click"] == exp["click"]
    assert sent["markdown"] is True


# ── Mattermost: Markdown post ───────────────────────────────────────────────
@pytest.mark.parametrize("name", COOLIFY_EVENTS)
def test_mattermost_posts_markdown(send, name):
    exp = EXPECTED[name]
    captured = send(name)["mattermost"]
    assert captured["headers"]["Authorization"] == "Bearer mm-token"
    sent = captured["json"]
    assert sent["channel_id"] == "a" * 26
    msg = sent["message"]
    _common_text(msg, exp)
    assert f"**{exp['name']}**" in msg
    assert f"]({exp['link']})" in msg
    assert not HTML_TAG.search(msg)


# ── Slack: mrkdwn text ──────────────────────────────────────────────────────
@pytest.mark.parametrize("name", COOLIFY_EVENTS)
def test_slack_sends_mrkdwn(send, name):
    exp = EXPECTED[name]
    text = send(name)["slack"]["json"]["text"]
    _common_text(text, exp)
    # Slack mrkdwn: *bold* and <url|text>; it renders **x** and [x](url) literally.
    assert f"*{exp['name']}*" in text
    assert "**" not in text
    assert f"<{exp['link']}|" in text
    assert f"]({exp['link']})" not in text
    assert not re.search(r"</?(b|code|a)\b", text)


# ── Discord: Markdown content, never empty, at most 2000 chars ──────────────
@pytest.mark.parametrize("name", COOLIFY_EVENTS)
def test_discord_sends_bounded_markdown(send, name):
    exp = EXPECTED[name]
    content = send(name)["discord"]["json"]["content"]
    assert content.strip()
    assert len(content) <= 2000
    _common_text(content, exp)
    assert f"**{exp['name']}**" in content
    assert not HTML_TAG.search(content)


def test_discord_truncates_long_message(project, smtp):
    payload = {**_load("generic"), "message": "x" * 3000}
    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(DISCORD_URL).mock(return_value=httpx.Response(204))
        mock.route().mock(return_value=httpx.Response(200, json={"ok": True}))
        resp = TestClient(app).post(f"/webhook/{project.token}", json=payload)
    assert resp.status_code == 200
    content = json.loads(route.calls.last.request.content)["content"]
    assert len(content) == 2000
    assert content.startswith("**billing-worker**")


# ── E-mail: plain text with the title as subject ────────────────────────────
@pytest.mark.parametrize("name", COOLIFY_EVENTS)
def test_email_is_plain_text(send, name):
    exp = EXPECTED[name]
    captured = send(name)
    msg = captured["email"]
    assert msg["From"] == "notify@example.com"
    assert msg["To"] == "ops@example.com"
    # Subject is the same title the other channels use.
    assert msg["Subject"] == captured["ntfy"]["json"]["title"]
    if "title" in exp:
        assert msg["Subject"] == exp["title"]
    assert msg.get_content_type() == "text/plain"
    body = msg.get_content()
    _common_text(body, exp)
    assert exp["link"] in body
    assert not HTML_TAG.search(body)
    assert "**" not in body


# ── Generic (non-Coolify) webhook via the per-project token ─────────────────
def test_generic_webhook_all_channels(send):
    exp = EXPECTED["generic"]
    captured = send("generic", coolify=False)
    tg = captured["telegram"]["json"]
    assert tg["parse_mode"] == "HTML"
    assert f'<a href="{exp["link"]}">' in tg["text"]
    ntfy = captured["ntfy"]["json"]
    assert ntfy["title"] == exp["title"]
    assert ntfy["priority"] == 3 and ntfy["click"] == exp["click"]
    assert "**billing-worker**" in captured["mattermost"]["json"]["message"]
    assert "*billing-worker*" in captured["slack"]["json"]["text"]
    assert "**" not in captured["slack"]["json"]["text"]
    assert f"<{exp['link']}|" in captured["slack"]["json"]["text"]
    assert "**billing-worker**" in captured["discord"]["json"]["content"]
    assert captured["email"]["Subject"] == exp["title"]
    for channel in ("mattermost", "discord"):
        key = "message" if channel == "mattermost" else "content"
        _common_text(captured[channel]["json"][key], exp)


@pytest.mark.parametrize("name", COOLIFY_EVENTS)
def test_coolify_fixture_also_works_on_project_endpoint(send, name):
    """The per-project endpoint formats a Coolify payload the same way."""
    captured = send(name, coolify=False)
    assert captured["telegram"]["json"]["parse_mode"] == "HTML"
    _common_text(captured["mattermost"]["json"]["message"], EXPECTED[name])
