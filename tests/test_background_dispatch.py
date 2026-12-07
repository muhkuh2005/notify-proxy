"""Webhook sends run after the response (issue #5).

A slow or hanging provider must not delay the answer to Coolify. TestClient
waits for background work before it returns, so the non-blocking tests drive
the ASGI app directly and watch the order of events.
"""
import asyncio
import json
import logging

import pytest
from fastapi.testclient import TestClient

from app.database import SessionLocal, engine
from app.main import app
from app.models import Bot, Destination, DestinationType, Project
from app.ratelimit import RateLimitMiddleware
from app.routes import webhook

PREFIX = "bg-wh-"
INCOMING = "test-incoming-token"


@pytest.fixture
def db():
    s = SessionLocal()
    try:
        yield s
    finally:
        s.rollback()
        pids = [p.id for p in s.query(Project).filter(Project.name.like(f"{PREFIX}%"))]
        if pids:
            s.query(Destination).filter(Destination.project_id.in_(pids)).delete(synchronize_session=False)
        s.query(Bot).filter(Bot.name.like(f"{PREFIX}%")).delete(synchronize_session=False)
        s.query(Project).filter(Project.name.like(f"{PREFIX}%")).delete(synchronize_session=False)
        s.commit()
        s.close()


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    async def ok(*a, **k):
        return True
    for mod in ("ntfy", "telegram", "mattermost", "slack", "discord", "email"):
        monkeypatch.setattr(f"app.notifiers.{mod}.send", ok)

    async def no_deployment(uuid):
        return None
    monkeypatch.setattr("app.services.coolify_sync.get_deployment_info", no_deployment)

    async def no_sleep(*a, **k):
        return None
    monkeypatch.setattr(webhook.asyncio, "sleep", no_sleep)


def _ntfy_project(db, name, **kw) -> tuple[Project, Destination]:
    p = Project(name=f"{PREFIX}{name}", **kw)
    b = Bot(name=f"{PREFIX}{name}-bot", type=DestinationType.ntfy, ntfy_url="https://ntfy.example")
    db.add_all([p, b])
    db.commit()
    d = Destination(project_id=p.id, bot_id=b.id, type=DestinationType.ntfy, ntfy_topic="alerts")
    db.add(d)
    db.commit()
    db.refresh(p)
    db.refresh(d)
    return p, d


async def _post(asgi_app, path: str, payload: dict, hold: asyncio.Event, sent: list,
                disconnect: bool = False):
    """POST through the ASGI app while every ntfy send blocks on ``hold``.

    Returns the response body once it is complete; the app task keeps running.
    Fails with TimeoutError if the response waits for the blocked send. With
    ``disconnect`` the client hangs up as soon as the response is complete,
    as real senders do.
    """
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
        "method": "POST", "scheme": "http", "path": path, "raw_path": path.encode(),
        "root_path": "", "query_string": b"",
        "headers": [(b"content-type", b"application/json"), (b"host", b"testserver")],
        "client": ("127.0.0.1", 50000), "server": ("testserver", 80),
    }
    request_sent = False
    body = bytearray()
    done = asyncio.Event()

    async def receive():
        nonlocal request_sent
        if not request_sent:
            request_sent = True
            return {"type": "http.request", "body": json.dumps(payload).encode(), "more_body": False}
        if disconnect:
            await done.wait()
            return {"type": "http.disconnect"}
        await asyncio.Event().wait()  # the client stays connected

    async def send(message):
        if message["type"] == "http.response.body":
            body.extend(message.get("body", b""))
            if not message.get("more_body"):
                done.set()

    task = asyncio.create_task(asgi_app(scope, receive, send))
    try:
        await asyncio.wait_for(done.wait(), timeout=2)
        assert sent == [], "send finished before the response"
        hold.set()
        await asyncio.wait_for(task, timeout=2)
    finally:
        hold.set()
        if not task.done():
            task.cancel()
    return json.loads(body)


def _blocking_ntfy(monkeypatch) -> tuple[asyncio.Event, list]:
    hold = asyncio.Event()
    sent: list = []

    async def slow_send(*args, **kwargs):
        await hold.wait()
        sent.append(args)
        return True
    monkeypatch.setattr("app.notifiers.ntfy.send", slow_send)
    return hold, sent


@pytest.mark.parametrize("disconnect", [False, True], ids=["client-stays", "client-hangs-up"])
@pytest.mark.parametrize("wrap", [False, True], ids=["bare", "ratelimit-middleware"])
def test_project_webhook_responds_before_the_send_completes(db, monkeypatch, wrap, disconnect):
    p, _ = _ntfy_project(db, f"nonblock-{wrap}-{disconnect}")
    asgi_app = RateLimitMiddleware(app) if wrap else app

    async def scenario():
        hold, sent = _blocking_ntfy(monkeypatch)
        body = await _post(asgi_app, f"/webhook/{p.token}", {"status": "finished"}, hold, sent,
                           disconnect=disconnect)
        return body, sent

    body, sent = asyncio.run(scenario())

    assert body == {"project": p.name, "queued": True}
    (args,) = sent
    assert args[:2] == ("https://ntfy.example", "alerts")


def test_coolify_webhook_responds_before_the_send_completes(db, monkeypatch):
    p, _ = _ntfy_project(db, "nonblock-coolify", coolify_uuid="bg-app-uuid")

    async def scenario():
        hold, sent = _blocking_ntfy(monkeypatch)
        payload = {"application_uuid": "bg-app-uuid", "status": "failed"}
        body = await _post(app, f"/webhook/coolify/{INCOMING}", payload, hold, sent)
        return body, sent

    body, sent = asyncio.run(scenario())

    assert body == {"routed": True, "project": p.name, "queued": True}
    assert len(sent) == 1


def test_background_dispatch_disables_permanently_dead_destination(db, monkeypatch):
    async def dead(*a, **k):
        return False, "400 Bad Request: chat not found"
    monkeypatch.setattr("app.notifiers.telegram.send_detail", dead)
    p = Project(name=f"{PREFIX}dead")
    b = Bot(name=f"{PREFIX}dead-bot", type=DestinationType.telegram, telegram_bot_token="t")
    db.add_all([p, b])
    db.commit()
    d = Destination(project_id=p.id, bot_id=b.id, type=DestinationType.telegram,
                    telegram_chat_id="123", enabled=True)
    db.add(d)
    db.commit()

    r = TestClient(app).post(f"/webhook/{p.token}", json={"status": "finished"})

    assert r.status_code == 200
    db.expire_all()
    assert db.get(Destination, d.id).enabled is False


def test_background_dispatch_skips_a_project_deleted_before_it_ran(caplog):
    with caplog.at_level(logging.WARNING, logger="app.routes.webhook"):
        asyncio.run(webhook._dispatch_in_background(-1, {"status": "finished"}))
    assert "project -1 no longer exists" in caplog.text


def test_no_database_connection_is_held_while_sending(db, monkeypatch):
    """A hanging provider must not drain the connection pool: with every
    connection checked out, the next request blocks the event loop on the
    pool and the whole app stops answering, /health included."""
    p, _ = _ntfy_project(db, "pool")
    db.close()  # the fixture's own session must not count
    checked_out: list[int] = []

    async def scenario():
        hold = asyncio.Event()
        sent: list = []

        async def slow_send(*args, **kwargs):
            checked_out.append(engine.pool.checkedout())
            await hold.wait()
            sent.append(args)
            return True
        monkeypatch.setattr("app.notifiers.ntfy.send", slow_send)
        await _post(app, f"/webhook/{p.token}", {"status": "finished"}, hold, sent)

    baseline = engine.pool.checkedout()
    asyncio.run(scenario())

    assert checked_out == [baseline]  # neither the request nor the background session


def test_dispatch_logs_a_destination_that_errors_unexpectedly(db, monkeypatch, caplog):
    p, d = _ntfy_project(db, "crash")

    def broken(dest):
        raise RuntimeError("defekt")
    monkeypatch.setattr(webhook, "_dest_target", broken)
    project = db.get(Project, p.id)

    with caplog.at_level(logging.ERROR, logger="app.routes.webhook"):
        results = asyncio.run(webhook._dispatch(project, {"status": "finished"}, db))

    assert results == [{"dest_id": d.id, "type": d.type, "ok": False, "error": "internal"}]
    assert f"dest={d.id}" in caplog.text
    assert "defekt" in caplog.text


def test_background_dispatch_logs_the_error_even_when_rollback_fails(db, monkeypatch, caplog):
    p, _ = _ntfy_project(db, "rollback")
    real_session = webhook.SessionLocal

    def session_with_broken_rollback():
        s = real_session()

        def broken():
            raise RuntimeError("rollback kaputt")
        s.rollback = broken
        return s
    monkeypatch.setattr(webhook, "SessionLocal", session_with_broken_rollback)

    async def boom(*a, **k):
        raise RuntimeError("kaputt")
    monkeypatch.setattr(webhook, "_dispatch", boom)

    with caplog.at_level(logging.ERROR, logger="app.routes.webhook"):
        asyncio.run(webhook._dispatch_in_background(p.id, {"status": "finished"}))

    assert f"background dispatch failed for project {p.id}" in caplog.text
    assert "rollback kaputt" in caplog.text


def test_background_dispatch_logs_unexpected_errors(db, monkeypatch, caplog):
    p, _ = _ntfy_project(db, "boom")

    async def boom(*a, **k):
        raise RuntimeError("kaputt")
    monkeypatch.setattr(webhook, "_dispatch", boom)

    with caplog.at_level(logging.ERROR, logger="app.routes.webhook"):
        asyncio.run(webhook._dispatch_in_background(p.id, {"status": "finished"}))

    assert f"background dispatch failed for project {p.id}" in caplog.text
    assert "kaputt" in caplog.text


@pytest.mark.parametrize("payload", [
    {"application_uuid": "u\nFORGED line", "application_name": "n\r\nFORGED " + "x" * 500, "status": "failed"},
    {"server_uuid": "s\nFORGED line"},  # empty ping
    {"application_uuid": {"nested": "\n"}, "status": "failed"},
], ids=["event", "ping", "non-string"])
def test_v5_0_0_16_4_1_coolify_payload_values_cannot_forge_log_lines(payload, caplog):
    with caplog.at_level(logging.DEBUG, logger="app.routes.webhook"):
        r = TestClient(app).post(f"/webhook/coolify/{INCOMING}", json=payload)

    assert r.status_code == 200
    messages = [rec.getMessage() for rec in caplog.records if rec.name == "app.routes.webhook"]
    assert any("coolify" in m for m in messages)
    for message in messages:
        assert "\n" not in message and "\r" not in message
        assert len(message) < 800
