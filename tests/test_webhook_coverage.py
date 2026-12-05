"""Gaps in app/routes/webhook.py: malformed bodies and per-destination send
wiring. The pure formatting helpers are tested in tests/test_webhook_format.py.

Every notifier is stubbed so nothing leaves the process; stubs record their
arguments so tests can assert what would have been sent.
"""
import asyncio
import logging

import pytest
from fastapi.testclient import TestClient

from app.database import SessionLocal, get_db
from app.main import app
from app.models import Bot, Destination, DestinationType, Project
from app.routes import webhook

PREFIX = "cov-wh-"


# ── Fixtures ────────────────────────────────────────────────────────────────
@pytest.fixture
def db():
    s = SessionLocal()
    # Route handlers must share this exact session (one SQLite connection).
    app.dependency_overrides[get_db] = lambda: s
    try:
        yield s
    finally:
        app.dependency_overrides.pop(get_db, None)
        s.rollback()
        pids = [p.id for p in s.query(Project).filter(Project.name.like(f"{PREFIX}%"))]
        if pids:
            s.query(Destination).filter(Destination.project_id.in_(pids)).delete(synchronize_session=False)
        s.query(Bot).filter(Bot.name.like(f"{PREFIX}%")).delete(synchronize_session=False)
        s.query(Project).filter(Project.name.like(f"{PREFIX}%")).delete(synchronize_session=False)
        s.commit()
        s.close()


@pytest.fixture
def sent(monkeypatch):
    """Stub every outbound channel; returns {channel: [args tuples]}."""
    calls: dict[str, list] = {}

    def recorder(name, result=True):
        async def _send(*args, **kwargs):
            calls.setdefault(name, []).append((args, kwargs))
            return result
        return _send

    for mod in ("ntfy", "telegram", "mattermost", "slack", "discord", "email"):
        monkeypatch.setattr(f"app.notifiers.{mod}.send", recorder(mod))
    monkeypatch.setattr("app.notifiers.telegram.send_detail", recorder("telegram_detail", (True, None)))

    async def no_deployment(uuid):
        calls.setdefault("deployment_info", []).append(uuid)
        return None
    monkeypatch.setattr("app.services.coolify_sync.get_deployment_info", no_deployment)

    async def no_sleep(*a, **k):
        return None
    monkeypatch.setattr(webhook.asyncio, "sleep", no_sleep)
    return calls


def _project(db, name, **kw) -> Project:
    p = Project(name=f"{PREFIX}{name}", **kw)
    db.add(p)
    db.commit()
    db.refresh(p)
    return p


def _bot(db, name, type_, **kw) -> Bot:
    b = Bot(name=f"{PREFIX}{name}", type=type_, **kw)
    db.add(b)
    db.commit()
    db.refresh(b)
    return b


def _dest(db, project, type_, bot=None, **kw) -> Destination:
    d = Destination(project_id=project.id, bot_id=bot.id if bot else None, type=type_, **kw)
    db.add(d)
    db.commit()
    db.refresh(d)
    return d


def _dispatch(db, project, payload):
    db.expire_all()
    p = db.get(Project, project.id)
    return asyncio.run(webhook._dispatch(p, payload, db))


# ── Malformed request bodies ────────────────────────────────────────────────
def test_project_webhook_with_invalid_json_dispatches_empty_payload(db, sent):
    p = _project(db, "badjson")
    bot = _bot(db, "badjson-ntfy", DestinationType.ntfy, ntfy_url="https://ntfy.example")
    d = _dest(db, p, DestinationType.ntfy, bot=bot, ntfy_topic="alerts")

    r = TestClient(app).post(f"/webhook/{p.token}", content=b"{not json",
                             headers={"content-type": "application/json"})

    assert r.status_code == 200
    assert r.json() == {"project": p.name, "results": [{"dest_id": d.id, "type": "ntfy", "ok": True}]}
    (args, kwargs), = sent["ntfy"]
    assert args[:3] == ("https://ntfy.example", "alerts", f"ℹ️ {p.name}: unknown")


def test_coolify_webhook_with_invalid_json_is_treated_as_empty_ping(db, sent):
    r = TestClient(app).post("/webhook/coolify/test-incoming-token", content=b"<html>",
                             headers={"content-type": "application/json"})
    assert r.status_code == 200
    assert r.json() == {"routed": False, "reason": "empty ping"}
    assert not any(k in sent for k in ("ntfy", "telegram_detail", "slack"))



@pytest.mark.parametrize("body", [b"[1]", b'"x"', b"42", b"null"])
def test_project_webhook_with_non_object_json_dispatches_empty_payload(db, sent, body):
    p = _project(db, f"nonobj-{body.hex()}")
    bot = _bot(db, f"nonobj-ntfy-{body.hex()}", DestinationType.ntfy, ntfy_url="https://ntfy.example")
    d = _dest(db, p, DestinationType.ntfy, bot=bot, ntfy_topic="alerts")

    r = TestClient(app).post(f"/webhook/{p.token}", content=body,
                             headers={"content-type": "application/json"})

    assert r.status_code == 200
    assert r.json() == {"project": p.name, "results": [{"dest_id": d.id, "type": "ntfy", "ok": True}]}
    (args, kwargs), = sent["ntfy"]
    assert args[:3] == ("https://ntfy.example", "alerts", f"ℹ️ {p.name}: unknown")


@pytest.mark.parametrize("body", [b"[1]", b'"x"', b"42", b"null"])
def test_coolify_webhook_with_non_object_json_is_treated_as_empty_ping(db, sent, body):
    r = TestClient(app).post("/webhook/coolify/test-incoming-token", content=body,
                             headers={"content-type": "application/json"})
    assert r.status_code == 200
    assert r.json() == {"routed": False, "reason": "empty ping"}
    assert not any(k in sent for k in ("ntfy", "telegram_detail", "slack"))

# ── Destination wiring ──────────────────────────────────────────────────────
def test_misconfigured_destinations_are_reported_not_sent(db, sent, caplog):
    p = _project(db, "misconf")
    tg = _bot(db, "mc-tg", DestinationType.telegram, telegram_bot_token="tok")
    nt = _bot(db, "mc-ntfy", DestinationType.ntfy, ntfy_url="https://ntfy.example")
    mm = _bot(db, "mc-mm", DestinationType.mattermost, mattermost_url="https://mm", mattermost_token="t")
    sl = _bot(db, "mc-slack", DestinationType.slack)
    dc = _bot(db, "mc-discord", DestinationType.discord)
    em = _bot(db, "mc-email", DestinationType.email, smtp_host="smtp.example", smtp_from="a@example.com")
    dests = [
        _dest(db, p, DestinationType.telegram, bot=tg),                  # no chat id
        _dest(db, p, DestinationType.ntfy, bot=nt),                      # no topic
        _dest(db, p, DestinationType.mattermost, bot=mm),                # no channel id
        _dest(db, p, DestinationType.slack, bot=sl),                     # bot without webhook URL
        _dest(db, p, DestinationType.discord, bot=dc),                   # bot without webhook URL
        _dest(db, p, DestinationType.email, bot=em),                     # no recipient
        _dest(db, p, DestinationType.telegram, telegram_chat_id="1"),    # legacy, no inline token
        _dest(db, p, DestinationType.ntfy, ntfy_topic="t"),              # legacy, no inline URL
        _dest(db, p, DestinationType.slack),                             # no bot, no legacy path
    ]

    with caplog.at_level(logging.WARNING, logger="app.routes.webhook"):
        results = _dispatch(db, p, {"status": "finished"})

    assert sorted(r["dest_id"] for r in results) == sorted(d.id for d in dests)
    assert all(r["ok"] is False and "disable" not in r for r in results)
    assert not any(k in sent for k in ("ntfy", "telegram_detail", "mattermost", "slack", "discord", "email"))
    assert sum("no usable config" in r.getMessage() for r in caplog.records) == len(dests)
    # A config gap is not a dead destination: nothing gets disabled.
    db.expire_all()
    assert all(db.get(Destination, d.id).enabled for d in dests)


def test_mattermost_destination_sends_markdown(db, sent):
    p = _project(db, "mm")
    mm = _bot(db, "mm-bot", DestinationType.mattermost,
              mattermost_url="https://mm.example", mattermost_token="mm-token")
    d = _dest(db, p, DestinationType.mattermost, bot=mm, mattermost_channel_id="chan-1")

    results = _dispatch(db, p, {"status": "failed", "application_name": "shop"})

    assert results == [{"dest_id": d.id, "type": DestinationType.mattermost, "ok": True}]
    (args, _), = sent["mattermost"]
    assert args[:3] == ("https://mm.example", "mm-token", "chan-1")
    assert args[3].startswith("**shop**  ❌ `failed`")


def test_legacy_inline_telegram_destination(db, sent):
    p = _project(db, "legacy-tg")
    d = _dest(db, p, DestinationType.telegram, telegram_bot_token="inline-tok", telegram_chat_id="42")

    results = _dispatch(db, p, {"status": "finished", "application_name": "api"})

    assert results == [{"dest_id": d.id, "type": DestinationType.telegram, "ok": True}]
    (args, _), = sent["telegram_detail"]
    assert args[:2] == ("inline-tok", "42")
    assert args[2].startswith("<b>api</b>")  # Telegram gets the HTML body


def test_legacy_inline_ntfy_destination(db, sent):
    p = _project(db, "legacy-ntfy")
    d = _dest(db, p, DestinationType.ntfy, ntfy_url="https://ntfy.legacy", ntfy_topic="old",
              ntfy_token="inline-ntfy-tok")

    results = _dispatch(db, p, {"status": "finished", "application_name": "api"})

    assert results == [{"dest_id": d.id, "type": DestinationType.ntfy, "ok": True}]
    (args, kwargs), = sent["ntfy"]
    assert args == ("https://ntfy.legacy", "old", "✅ api: finished",
                    "api  ✅ finished", "inline-ntfy-tok")
    assert kwargs == {}  # legacy path: plain text, no priority/tags/markdown


def test_hostile_payload_reaches_every_channel_readably(db, sent):
    """Telegram gets escaped HTML it can parse; every other channel gets the
    original characters, never HTML entities."""
    p = _project(db, "esc")
    tg = _bot(db, "esc-tg", DestinationType.telegram, telegram_bot_token="tok")
    nt = _bot(db, "esc-ntfy", DestinationType.ntfy, ntfy_url="https://ntfy.example")
    mm = _bot(db, "esc-mm", DestinationType.mattermost, mattermost_url="https://mm", mattermost_token="t")
    sl = _bot(db, "esc-slack", DestinationType.slack, slack_url="https://hooks.slack.example/x")
    dc = _bot(db, "esc-discord", DestinationType.discord, discord_url="https://discord.example/x")
    em = _bot(db, "esc-email", DestinationType.email, smtp_host="smtp.example", smtp_from="a@example.com")
    _dest(db, p, DestinationType.telegram, bot=tg, telegram_chat_id="1")
    _dest(db, p, DestinationType.ntfy, bot=nt, ntfy_topic="t")
    _dest(db, p, DestinationType.mattermost, bot=mm, mattermost_channel_id="c")
    _dest(db, p, DestinationType.slack, bot=sl)
    _dest(db, p, DestinationType.discord, bot=dc)
    _dest(db, p, DestinationType.email, bot=em, email_to="ops@example.com")

    results = _dispatch(db, p, {
        "event": "deployment_failed",
        "application_name": "api",
        "message": "Build error: exit code < 0 & retry",
    })

    assert all(r["ok"] for r in results) and len(results) == 6
    (tg_args, _), = sent["telegram_detail"]
    assert tg_args[2].endswith("\nBuild error: exit code &lt; 0 &amp; retry")
    plain = "\nBuild error: exit code < 0 & retry"
    (nt_args, _), = sent["ntfy"]
    (mm_args, _), = sent["mattermost"]
    (sl_args, _), = sent["slack"]
    (dc_args, _), = sent["discord"]
    (em_args, _), = sent["email"]
    for text in (nt_args[3], mm_args[3], dc_args[1], em_args[8]):
        assert text.endswith(plain)
        assert "&lt;" not in text and "&amp;" not in text
    # Slack is the exception: it requires &, < and > as entities and renders
    # them as the original characters.
    assert sl_args[1].endswith("\nBuild error: exit code &lt; 0 &amp; retry")
