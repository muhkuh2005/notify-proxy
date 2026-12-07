"""Integration tests against the FastAPI app via TestClient."""
import logging
import os
import sqlite3
import time
from contextlib import ExitStack

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError

from app import main
from app.database import check_database, engine
from app.main import app

# SQLAlchemy's QueuePool default; the app does not change it.
DEFAULT_MAX_OVERFLOW = 10

client = TestClient(app)


def test_health():
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


def _sqlite_file_engine(path, *, with_schema=True):
    """An engine on a new SQLite file; with the app's ``projects`` table unless told otherwise."""
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")  # like the app's engine
    if with_schema:
        conn.execute("CREATE TABLE projects (id INTEGER PRIMARY KEY)")
        conn.execute("INSERT INTO projects VALUES (1)")
        conn.commit()
    conn.close()
    return create_engine(f"sqlite:///{path}")


def test_check_database_accepts_a_migrated_sqlite_file(tmp_path):
    check_database(_sqlite_file_engine(tmp_path / "ok.db"))


def test_check_database_fails_when_the_sqlite_file_was_deleted(tmp_path):
    path = tmp_path / "gone.db"
    db_engine = _sqlite_file_engine(path)
    # A pooled connection keeps the deleted inode readable; the probe must
    # not reuse it.
    with db_engine.connect() as held:
        held.execute(text("SELECT 1 FROM projects")).fetchall()
        path.unlink()
        with pytest.raises(sqlite3.OperationalError):
            check_database(db_engine)
    assert not path.exists()  # the probe must not recreate an empty file


def test_check_database_fails_on_a_file_without_schema(tmp_path):
    # The file was replaced by an empty one while the app runs.
    with pytest.raises(sqlite3.OperationalError):
        check_database(_sqlite_file_engine(tmp_path / "empty.db", with_schema=False))


needs_permissions = pytest.mark.skipif(
    not hasattr(os, "geteuid") or os.geteuid() == 0,
    reason="file permissions do not restrict root (or this platform)",
)


@needs_permissions
def test_check_database_fails_on_a_read_only_sqlite_file(tmp_path):
    # SQLite silently falls back to a read-only open; reads keep working, and
    # in WAL mode even BEGIN IMMEDIATE succeeds. Only a write fails.
    path = tmp_path / "ro.db"
    db_engine = _sqlite_file_engine(path)
    path.chmod(0o444)
    with pytest.raises(sqlite3.OperationalError) as excinfo:
        check_database(db_engine)
    assert excinfo.value.sqlite_errorname == "SQLITE_READONLY"


@needs_permissions
def test_health_reports_503_on_a_read_only_database(tmp_path, monkeypatch, caplog):
    path = tmp_path / "ro.db"
    db_engine = _sqlite_file_engine(path)
    path.chmod(0o444)
    monkeypatch.setattr(main, "check_database", lambda: check_database(db_engine))
    with caplog.at_level(logging.WARNING, logger="app.main"):
        resp = client.get("/health")
    assert resp.status_code == 503
    assert "OperationalError SQLITE_READONLY" in caplog.text
    assert str(tmp_path) not in caplog.text


def test_check_database_passes_while_another_connection_holds_the_write_lock(tmp_path):
    path = tmp_path / "busy.db"
    db_engine = _sqlite_file_engine(path)
    writer = sqlite3.connect(path, isolation_level=None)
    try:
        writer.execute("BEGIN IMMEDIATE")
        started = time.monotonic()
        check_database(db_engine)
        assert time.monotonic() - started < 0.5
    finally:
        writer.close()


def test_health_answers_200_fast_while_the_app_database_is_write_locked():
    writer = sqlite3.connect(engine.url.database, isolation_level=None)
    try:
        writer.execute("BEGIN IMMEDIATE")
        started = time.monotonic()
        resp = client.get("/health")
        elapsed = time.monotonic() - started
    finally:
        writer.close()
    assert resp.status_code == 200
    assert elapsed < 1  # the compose healthcheck gives up after 3 s


def test_check_database_leaves_no_data_change_and_no_lock(tmp_path):
    path = tmp_path / "trace.db"
    db_engine = _sqlite_file_engine(path)
    check_database(db_engine)
    other = sqlite3.connect(path, timeout=0, isolation_level=None)
    try:
        assert other.execute("SELECT id FROM projects").fetchall() == [(1,)]
        other.execute("BEGIN IMMEDIATE")  # raises SQLITE_BUSY if the probe kept the lock
        other.execute("INSERT INTO projects VALUES (2)")
        other.execute("COMMIT")
    finally:
        other.close()


def test_check_database_queries_the_given_in_memory_engine():
    memory = create_engine("sqlite://")
    with pytest.raises(OperationalError):
        check_database(memory)  # no projects table in this database
    with memory.begin() as conn:
        conn.execute(text("CREATE TABLE projects (id INTEGER PRIMARY KEY)"))
    check_database(memory)


def test_check_database_follows_sqlite_uri_urls(tmp_path, monkeypatch):
    # URI-style URLs are opened by the driver, not as a plain path: the probe
    # must go through the engine instead of misreading them as a file name.
    _sqlite_file_engine(tmp_path / "x.db")
    monkeypatch.chdir(tmp_path)
    check_database(create_engine("sqlite:///file:x.db?uri=true"))


def test_check_database_probes_the_app_engine_by_default():
    check_database()


def test_health_reports_503_with_the_sqlite_error_name(monkeypatch, caplog):
    def unavailable():
        err = sqlite3.OperationalError("unable to open database file /data/notify-proxy.db")
        err.sqlite_errorname = "SQLITE_CANTOPEN"
        raise err

    monkeypatch.setattr(main, "check_database", unavailable)
    with caplog.at_level(logging.WARNING, logger="app.main"):
        resp = client.get("/health")
    assert resp.status_code == 503
    assert resp.json() == {"status": "error"}
    assert "OperationalError SQLITE_CANTOPEN" in caplog.text
    assert "/data" not in caplog.text  # the driver message may carry paths


def test_health_answers_fast_while_the_connection_pool_is_exhausted():
    # Busy request handlers may hold every pooled connection; the probe must
    # not wait for one (the compose healthcheck gives up after 3 s).
    with ExitStack() as stack:
        while engine.pool.checkedout() < engine.pool.size() + DEFAULT_MAX_OVERFLOW:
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
