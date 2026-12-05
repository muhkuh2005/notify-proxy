"""Integration tests against the FastAPI app via TestClient."""
import logging
import sqlite3
import time
from contextlib import ExitStack

import pytest
from fastapi.testclient import TestClient

from app.database import POOL_MAX_OVERFLOW, POOL_SIZE, check_database, engine
from app.main import app

client = TestClient(app)


def test_health():
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


def _sqlite_db(path, *, with_schema=True):
    """Create a SQLite file at ``path``; with the app's ``projects`` table unless told otherwise."""
    conn = sqlite3.connect(path)
    if with_schema:
        conn.execute("CREATE TABLE projects (id INTEGER PRIMARY KEY)")
        conn.commit()
    conn.close()
    return f"sqlite:///{path}"


def test_check_database_accepts_a_migrated_sqlite_file(tmp_path):
    check_database(_sqlite_db(tmp_path / "ok.db"))


def test_check_database_fails_when_the_sqlite_file_was_deleted(tmp_path):
    path = tmp_path / "gone.db"
    url = _sqlite_db(path)
    # A connection that stays open keeps the deleted inode readable; the
    # probe must not reuse such a connection.
    held = sqlite3.connect(path)
    held.execute("SELECT 1 FROM projects").fetchall()
    path.unlink()
    try:
        with pytest.raises(sqlite3.Error):
            check_database(url)
        assert not path.exists()  # the probe must not recreate an empty file
    finally:
        held.close()


def test_check_database_fails_on_a_file_without_schema(tmp_path):
    # A volume that was lost and recreated empty is not healthy either.
    with pytest.raises(sqlite3.Error):
        check_database(_sqlite_db(tmp_path / "empty.db", with_schema=False))


def test_check_database_uses_the_engine_for_non_file_urls():
    check_database("sqlite://")


def test_health_reports_503_when_the_database_is_unavailable(tmp_path, override_settings, caplog):
    missing = tmp_path / "missing" / "notify-proxy.db"
    override_settings(database_url=f"sqlite:///{missing}")
    with caplog.at_level(logging.WARNING, logger="app.main"):
        resp = client.get("/health")
    assert resp.status_code == 503
    assert resp.json() == {"status": "error"}
    assert "OperationalError" in caplog.text
    assert str(missing) not in caplog.text  # only the exception class is logged


def test_health_answers_fast_while_the_connection_pool_is_exhausted():
    # Busy request handlers may hold every pooled connection; the probe must
    # not wait for one (the compose healthcheck gives up after 3 s).
    capacity = POOL_SIZE + POOL_MAX_OVERFLOW
    with ExitStack() as stack:
        for _ in range(capacity):
            stack.enter_context(engine.connect())
        started = time.monotonic()
        resp = client.get("/health")
        elapsed = time.monotonic() - started
    assert resp.status_code == 200
    assert elapsed < 2


def test_unknown_project_webhook_404():
    resp = client.post("/webhook/does-not-exist", json={"status": "finished"})
    assert resp.status_code == 404


def test_coolify_webhook_wrong_token_404():
    resp = client.post("/webhook/coolify/wrong-token", json={"status": "finished"})
    assert resp.status_code == 404


def test_coolify_webhook_empty_ping_ignored():
    resp = client.post("/webhook/coolify/test-incoming-token", json={})
    assert resp.status_code == 200
    assert resp.json() == {"routed": False, "reason": "empty ping"}


def test_admin_requires_auth():
    resp = client.get("/admin")
    assert resp.status_code == 401


def test_admin_accepts_valid_basic_auth():
    resp = client.get("/admin", auth=("admin", "test-password"))
    assert resp.status_code == 200


AUTH = ("admin", "test-password")


def test_new_bot_page_offers_mattermost():
    page = client.get("/admin/bots/new", auth=AUTH)
    assert page.status_code == 200
    assert 'value="mattermost"' in page.text


def test_create_and_edit_mattermost_bot_renders():
    r = client.post(
        "/admin/bots/new",
        auth=AUTH,
        data={
            "name": "mm-test",
            "bot_type": "mattermost",
            "mattermost_url": "https://mm.example.com",
            "mattermost_token": "tok",
            "mattermost_team": "team",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert client.get("/admin/bots", auth=AUTH).status_code == 200
    # the bot's edit page must render the mattermost branch
    bots = client.get("/admin/bots", auth=AUTH).text
    assert "mm-test" in bots


def test_project_edit_renders_mattermost_target_form():
    r = client.post(
        "/admin/projects/new", auth=AUTH, data={"name": "p-mm"}, follow_redirects=False
    )
    assert r.status_code == 303
    page = client.get(r.headers["location"], auth=AUTH)
    assert page.status_code == 200
    assert "target-mattermost" in page.text
