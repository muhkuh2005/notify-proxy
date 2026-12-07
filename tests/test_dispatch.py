"""Notification dispatch (filter modes) and Coolify webhook routing."""
import asyncio
import logging

import pytest
from fastapi.testclient import TestClient

from app.database import SessionLocal, get_db
from app.main import app
from app.models import AuditLog, Bot, Destination, DestinationType, FilterMode, Project
from app.routes import webhook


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
        s.close()


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    async def ok(*a, **k):
        return True
    for mod in ("ntfy", "telegram", "mattermost", "slack", "discord", "email"):
        monkeypatch.setattr(f"app.notifiers.{mod}.send", ok)


@pytest.fixture(autouse=True)
def clean(db):
    yield
    db.query(Destination).delete()
    db.query(Bot).delete()
    db.query(Project).delete()
    db.query(AuditLog).delete()
    db.commit()


def _bot(db, name):
    b = Bot(name=name, type=DestinationType.ntfy, ntfy_url="https://n")
    db.add(b)
    db.commit()
    db.refresh(b)
    return b


def _project(db, name, fm=FilterMode.all, **kw):
    p = Project(name=name, filter_mode=fm, **kw)
    db.add(p)
    db.commit()
    db.refresh(p)
    return p


def _dest(db, p, b, enabled=True, fm=None):
    d = Destination(project_id=p.id, bot_id=b.id, type=DestinationType.ntfy,
                    ntfy_topic="t", enabled=enabled, filter_mode=fm)
    db.add(d)
    db.commit()
    db.refresh(d)
    return d


def _run(pid, payload, db):
    db.expire_all()
    p = db.query(Project).filter(Project.id == pid).first()
    return asyncio.run(webhook._dispatch(p, payload, db))


CLEAN = {"status": "finished"}
ERROR = {"status": "failed"}


# ── Filter modes ────────────────────────────────────────────────────────────
def test_dispatch_all_sends_to_all_enabled(db):
    p = _project(db, "d-all")
    b = _bot(db, "d-all-b")
    _dest(db, p, b)
    _dest(db, p, b)
    assert len(_run(p.id, CLEAN, db)) == 2


def test_dispatch_errors_only_filters_clean(db):
    p = _project(db, "d-eo", fm=FilterMode.errors_only)
    b = _bot(db, "d-eo-b")
    _dest(db, p, b)
    assert _run(p.id, CLEAN, db) == []
    assert len(_run(p.id, ERROR, db)) == 1


def test_dispatch_errors_only_drops_success_with_error_like_message(db):
    p = _project(db, "d-eo-words", fm=FilterMode.errors_only)
    b = _bot(db, "d-eo-w-b")
    _dest(db, p, b)
    ok = {"event": "deployment_success", "message": "download finished"}
    assert _run(p.id, ok, db) == []
    assert _run(p.id, {"message": "graceful shutdown complete"}, db) == []
    assert len(_run(p.id, {"event": "deployment_failed", "message": "all good"}, db)) == 1


def test_dispatch_ntfy_success_with_error_like_message_is_not_alarmed(db, monkeypatch):
    calls = []

    async def rec(*a, **k):
        calls.append(k)
        return True
    monkeypatch.setattr("app.notifiers.ntfy.send", rec)
    p = _project(db, "d-prio-words")
    b = _bot(db, "d-prio-w-b")
    _dest(db, p, b)
    _run(p.id, {"event": "deployment_success", "message": "download finished"}, db)
    assert calls[-1]["priority"] == 3 and calls[-1]["tags"] == ["white_check_mark"]


def test_dispatch_off_skips_everything(db):
    p = _project(db, "d-off", fm=FilterMode.off)
    b = _bot(db, "d-off-b")
    _dest(db, p, b)
    assert _run(p.id, ERROR, db) == []


def test_dispatch_destination_override_beats_project(db):
    p = _project(db, "d-ov", fm=FilterMode.all)
    b = _bot(db, "d-ov-b")
    d_off = _dest(db, p, b, fm=FilterMode.off)
    d_on = _dest(db, p, b, fm=None)  # inherits project 'all'
    ids = {r["dest_id"] for r in _run(p.id, CLEAN, db)}
    assert d_on.id in ids and d_off.id not in ids


def test_dispatch_disabled_destination_ignored(db):
    p = _project(db, "d-dis")
    b = _bot(db, "d-dis-b")
    _dest(db, p, b, enabled=False)
    assert _run(p.id, CLEAN, db) == []


def test_dispatch_ntfy_auto_priority_tags_click(db, monkeypatch):
    calls = []

    async def rec(*a, **k):
        calls.append(k)
        return True
    monkeypatch.setattr("app.notifiers.ntfy.send", rec)
    p = _project(db, "d-prio")
    b = _bot(db, "d-prio-b")
    _dest(db, p, b)
    _run(p.id, {"status": "failed", "application_url": "https://app"}, db)
    assert calls[-1]["priority"] == 4 and calls[-1]["tags"] == ["rotating_light"]
    assert calls[-1]["click"] == "https://app" and calls[-1]["markdown"] is True
    calls.clear()
    _run(p.id, {"status": "finished"}, db)
    assert calls[-1]["priority"] == 3 and calls[-1]["tags"] == ["white_check_mark"]


def test_dispatch_ntfy_priority_override(db, monkeypatch):
    calls = []

    async def rec(*a, **k):
        calls.append(k)
        return True
    monkeypatch.setattr("app.notifiers.ntfy.send", rec)
    p = _project(db, "d-ovr")
    b = _bot(db, "d-ovr-b")
    db.add(Destination(project_id=p.id, bot_id=b.id, type=DestinationType.ntfy,
                       ntfy_topic="t", ntfy_priority=5))
    db.commit()
    _run(p.id, {"status": "finished"}, db)  # auto would be 3; override forces 5
    assert calls[-1]["priority"] == 5


def test_dispatch_slack_discord_email(db):
    p = _project(db, "d-multi")
    slack_bot = Bot(name="d-slack", type=DestinationType.slack, ntfy_url=None, slack_url="https://hooks.slack/x")
    disc_bot = Bot(name="d-disc", type=DestinationType.discord, discord_url="https://discord/x")
    mail_bot = Bot(name="d-mail", type=DestinationType.email, smtp_host="smtp.x", smtp_from="a@x")
    db.add_all([slack_bot, disc_bot, mail_bot])
    db.commit()
    db.refresh(slack_bot)
    db.refresh(disc_bot)
    db.refresh(mail_bot)
    db.add(Destination(project_id=p.id, bot_id=slack_bot.id, type=DestinationType.slack))
    db.add(Destination(project_id=p.id, bot_id=disc_bot.id, type=DestinationType.discord))
    db.add(Destination(project_id=p.id, bot_id=mail_bot.id, type=DestinationType.email, email_to="to@x"))
    db.commit()
    res = _run(p.id, CLEAN, db)
    assert len(res) == 3 and all(r["ok"] for r in res)


# ── Retry / resilience ──────────────────────────────────────────────────────
def test_retry_send_recovers_after_failure(monkeypatch):
    async def noop(*a, **k):
        return None
    monkeypatch.setattr(webhook.asyncio, "sleep", noop)  # no real backoff delay
    n = {"c": 0}

    async def factory():
        n["c"] += 1
        return n["c"] >= 2   # fail once, succeed on the 2nd attempt
    assert asyncio.run(webhook._retry_send("lbl", factory)) is True
    assert n["c"] == 2


def test_retry_send_exhausts_and_logs_error(monkeypatch, caplog):
    import logging
    async def noop(*a, **k):
        return None
    monkeypatch.setattr(webhook.asyncio, "sleep", noop)

    async def always_fail():
        return False
    with caplog.at_level(logging.ERROR):
        assert asyncio.run(webhook._retry_send("dest=9 type=ntfy", always_fail)) is False
    assert any("DROPPED" in r.getMessage() for r in caplog.records)


def test_retry_send_swallows_exceptions(monkeypatch):
    async def noop(*a, **k):
        return None
    monkeypatch.setattr(webhook.asyncio, "sleep", noop)

    async def boom():
        raise RuntimeError("provider exploded")
    assert asyncio.run(webhook._retry_send("lbl", boom)) is False


# ── Coolify routing ─────────────────────────────────────────────────────────
def _post_coolify(payload):
    return TestClient(app).post("/webhook/coolify/test-incoming-token", json=payload)


def test_coolify_routes_by_application_uuid(db):
    _project(db, "cf-uuid", coolify_uuid="UUID-A")
    body = _post_coolify({"application_uuid": "UUID-A", "status": "finished"}).json()
    assert body["routed"] and body["project"] == "cf-uuid"


def test_coolify_routes_by_name(db):
    _project(db, "cf-name")
    body = _post_coolify({"application_name": "cf-name", "status": "finished"}).json()
    assert body["project"] == "cf-name"


def test_coolify_routes_by_server_uuid(db):
    _project(db, "cf-srv", coolify_server_uuid="SRV-X")
    body = _post_coolify({"server_uuid": "SRV-X", "status": "finished"}).json()
    assert body["project"] == "cf-srv"


def test_coolify_falls_back_to_default(db):
    db.query(Project).update({Project.is_default: False})
    db.commit()
    _project(db, "cf-default", is_default=True)
    body = _post_coolify({"application_uuid": "NOPE", "status": "finished"}).json()
    assert body["routed"] and body["project"] == "cf-default"


def test_coolify_no_match_no_default_dropped(db):
    db.query(Project).update({Project.is_default: False})
    db.commit()
    body = _post_coolify({"application_uuid": "NOPE-2", "status": "finished"}).json()
    assert body["routed"] is False


# ── Permanent-failure circuit breaker ───────────────────────────────────────
def test_tg_permanent_classifier():
    assert webhook._tg_permanent("400 Bad Request: chat not found")
    assert webhook._tg_permanent("403 Forbidden: bot was blocked by the user")
    assert not webhook._tg_permanent("429 Too Many Requests")
    assert not webhook._tg_permanent(None)


def test_dispatch_disables_dest_on_permanent_error(db, monkeypatch):
    async def dead(*a, **k):
        return False, "400 Bad Request: chat not found"
    monkeypatch.setattr("app.notifiers.telegram.send_detail", dead)

    p = _project(db, "d-perm")
    b = Bot(name="d-perm-b", type=DestinationType.telegram, telegram_bot_token="t")
    db.add(b)
    db.commit()
    db.refresh(b)
    d = Destination(project_id=p.id, bot_id=b.id, type=DestinationType.telegram,
                    telegram_chat_id="123", enabled=True)
    db.add(d)
    db.commit()
    db.refresh(d)

    res = _run(p.id, CLEAN, db)
    assert res and res[0]["disable"] is True
    db.expire_all()
    assert db.get(Destination, d.id).enabled is False  # no longer retried


def test_dispatch_transient_error_keeps_dest_enabled(db, monkeypatch, override_settings):
    async def flaky(*a, **k):
        return False, "429 Too Many Requests"
    monkeypatch.setattr("app.notifiers.telegram.send_detail", flaky)
    override_settings(notify_retry_attempts=1)

    p = _project(db, "d-trans")
    b = Bot(name="d-trans-b", type=DestinationType.telegram, telegram_bot_token="t")
    db.add(b)
    db.commit()
    db.refresh(b)
    d = Destination(project_id=p.id, bot_id=b.id, type=DestinationType.telegram,
                    telegram_chat_id="123", enabled=True)
    db.add(d)
    db.commit()
    db.refresh(d)

    _run(p.id, CLEAN, db)
    db.expire_all()
    assert db.get(Destination, d.id).enabled is True  # transient -> stays


def _raising_dispatch_setup(db, monkeypatch, name, **project_kw):
    """Two ntfy dests around a telegram dest whose send-factory construction
    raises (a programming error, not a transport failure)."""
    sent = []

    async def ok(*a, **k):
        sent.append(a)
        return True
    monkeypatch.setattr("app.notifiers.ntfy.send", ok)
    monkeypatch.setattr("app.notifiers.telegram.send_detail", ok)  # never hit the network

    def broken_factory(*a, **k):
        raise RuntimeError("factory bug token=SECRET")
    monkeypatch.setattr(webhook, "_telegram_factory", broken_factory)

    p = _project(db, name, **project_kw)
    nb = _bot(db, f"{name}-nb")
    tb = Bot(name=f"{name}-tb", type=DestinationType.telegram, telegram_bot_token="t")
    db.add(tb)
    db.commit()
    db.refresh(tb)
    first = _dest(db, p, nb)
    broken = Destination(project_id=p.id, bot_id=tb.id, type=DestinationType.telegram,
                         telegram_chat_id="123", enabled=True)
    db.add(broken)
    db.commit()
    db.refresh(broken)
    last = _dest(db, p, nb)
    return p, first, broken, last, sent


def test_dispatch_reports_and_logs_destination_whose_send_raised(db, monkeypatch, caplog):
    p, first, broken, last, sent = _raising_dispatch_setup(db, monkeypatch, "d-raise")

    with caplog.at_level(logging.ERROR, logger="app.routes.webhook"):
        res = _run(p.id, CLEAN, db)

    assert len(sent) == 2  # the other destinations were still delivered
    by_id = {r["dest_id"]: r for r in res}
    assert by_id[first.id]["ok"] is True and by_id[last.id]["ok"] is True
    assert by_id[broken.id] == {"dest_id": broken.id, "type": DestinationType.telegram,
                                "ok": False, "error": "internal"}
    recs = [r for r in caplog.records if r.levelno == logging.ERROR and r.exc_info]
    assert len(recs) == 1
    msg = recs[0].getMessage()
    assert "project=d-raise" in msg and f"dest={broken.id}" in msg
    assert isinstance(recs[0].exc_info[1], RuntimeError)
    db.expire_all()
    assert db.get(Destination, broken.id).enabled is True  # a bug is not a dead destination


def test_webhook_response_hides_exception_details_of_raising_destination(db, monkeypatch):
    _, _, broken, _, sent = _raising_dispatch_setup(
        db, monkeypatch, "cf-raise", coolify_uuid="UUID-RAISE")

    resp = _post_coolify({"application_uuid": "UUID-RAISE", "status": "finished"})

    assert resp.status_code == 200
    # The healthy destinations still get their message (sent by the background
    # task before TestClient returns); the per-destination "internal" entry is
    # covered by test_dispatch_reports_and_logs_destination_whose_send_raised.
    assert len(sent) == 2
    assert resp.json() == {"routed": True, "project": "cf-raise", "queued": True}
    assert "SECRET" not in resp.text and "factory bug" not in resp.text


# ── Event-category filter ───────────────────────────────────────────────────
DEPLOY = {"event": "deployment_success", "application_uuid": "x"}
TASK = {"event": "task_success", "task_uuid": "t"}
BACKUP = {"event": "backup_failed"}


def test_event_filter_all_passes_everything(db):
    p = _project(db, "ef-all")  # event_filter defaults 'all'
    b = _bot(db, "ef-all-b")
    _dest(db, p, b)
    assert len(_run(p.id, TASK, db)) == 1
    assert len(_run(p.id, DEPLOY, db)) == 1


def test_event_filter_no_scheduled_drops_tasks(db):
    p = _project(db, "ef-nosched", event_filter="deployment,server")
    b = _bot(db, "ef-ns-b")
    _dest(db, p, b)
    assert _run(p.id, TASK, db) == []          # scheduled_task dropped
    assert len(_run(p.id, DEPLOY, db)) == 1     # deployment passes
    assert len(_run(p.id, BACKUP, db)) == 1     # server passes


def test_event_filter_deployments_only(db):
    p = _project(db, "ef-deponly", event_filter="deployment")
    b = _bot(db, "ef-do-b")
    _dest(db, p, b)
    assert len(_run(p.id, DEPLOY, db)) == 1
    assert _run(p.id, TASK, db) == []
    assert _run(p.id, BACKUP, db) == []


def test_event_filter_unknown_category_never_dropped(db):
    p = _project(db, "ef-unk", event_filter="deployment")
    b = _bot(db, "ef-unk-b")
    _dest(db, p, b)
    assert len(_run(p.id, {"status": "finished"}, db)) == 1  # 'other' passes fail-open


def test_event_filter_dest_override_beats_project(db):
    p = _project(db, "ef-ov", event_filter="deployment")
    b = _bot(db, "ef-ov-b")
    d = _dest(db, p, b)
    d.event_filter = "all"
    db.commit()
    assert len(_run(p.id, TASK, db)) == 1  # dest override re-allows tasks
