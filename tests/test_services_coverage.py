"""Coverage for app.services.verification, settings_store and the remaining
branches of coolify_sync (skip rules, rollback, get_deployment_info).

Module-level config (VERIFICATION_BOT_TOKEN, COOLIFY_*) is read at import time,
so tests monkeypatch the module attributes. Coolify HTTP is mocked with respx,
as in tests/test_coolify_sync.py.
"""
import asyncio
import logging
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import respx

from app.database import Base, SessionLocal, engine
from app.models import Project, Setting
from app.services import coolify_sync, settings_store, verification

Base.metadata.create_all(bind=engine)

BASE = "https://cf.example.test"


def _run(coro):
    return asyncio.run(coro)


# ── verification ────────────────────────────────────────────────────────────
@pytest.fixture
def clock(monkeypatch):
    """Controllable now_utc for verification; _pending is cleared around each test."""
    state = {"now": datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)}
    monkeypatch.setattr(verification, "now_utc", lambda: state["now"])
    verification._pending.clear()
    yield state
    verification._pending.clear()


@pytest.mark.parametrize("token, expected", [("123:abc", True), ("", False)])
def test_verification_is_configured(monkeypatch, token, expected):
    monkeypatch.setattr(verification, "VERIFICATION_BOT_TOKEN", token)
    assert verification.is_configured() is expected


def test_verification_create_stores_entry_with_ten_minute_expiry(clock):
    code = verification.create(5, "@alice")
    assert len(code) == 6 and code == code.upper()
    int(code, 16)  # hex code
    assert verification._pending[code] == {
        "dest_id": 5,
        "label": "@alice",
        "expires": clock["now"] + timedelta(minutes=10),
    }


def test_verification_get_by_dest_finds_matching_entry(clock):
    c1 = verification.create(1, "one")
    c2 = verification.create(2, "two")
    assert verification.get_by_dest(2) == (c2, verification._pending[c2])
    assert verification.get_by_dest(1)[0] == c1
    assert verification.get_by_dest(3) is None


def test_verification_expired_codes_are_swept(clock):
    old = verification.create(1, "old")
    clock["now"] += timedelta(minutes=5)
    fresh = verification.create(2, "fresh")
    clock["now"] += timedelta(minutes=5, seconds=1)  # old is now past its expiry
    assert verification.get_by_dest(1) is None
    assert old not in verification._pending
    assert verification.get_by_dest(2) == (fresh, verification._pending[fresh])


def test_verification_code_valid_at_exact_expiry(clock):
    verification.create(1, "x")
    clock["now"] += timedelta(minutes=10)  # expires == now, not < now
    assert verification.get_by_dest(1) is not None


def test_verification_create_sweeps_expired_entries(clock):
    old = verification.create(1, "old")
    clock["now"] += timedelta(minutes=11)
    new = verification.create(2, "new")
    assert list(verification._pending) == [new]
    assert old not in verification._pending


def test_verification_remove_is_idempotent(clock):
    code = verification.create(1, "x")
    verification.remove(code)
    assert code not in verification._pending
    verification.remove(code)  # unknown code: no error
    verification.remove("NOPE00")
    assert verification._pending == {}


# ── settings_store ──────────────────────────────────────────────────────────
KEY = "coverage_test_setting"


@pytest.fixture
def db():
    s = SessionLocal()
    s.query(Setting).filter(Setting.key == KEY).delete()
    s.commit()
    try:
        yield s
    finally:
        s.rollback()
        s.query(Setting).filter(Setting.key == KEY).delete()
        s.commit()
        s.close()


def test_get_setting_falls_back_to_env_then_default(db, monkeypatch):
    monkeypatch.delenv(KEY.upper(), raising=False)
    assert settings_store.get_setting(db, KEY) == ""
    assert settings_store.get_setting(db, KEY, "dflt") == "dflt"
    monkeypatch.setenv(KEY.upper(), "from-env")
    assert settings_store.get_setting(db, KEY, "dflt") == "from-env"


def test_set_setting_inserts_then_updates_and_db_wins_over_env(db, monkeypatch):
    monkeypatch.setenv(KEY.upper(), "from-env")
    settings_store.set_setting(db, KEY, "v1")
    assert settings_store.get_setting(db, KEY) == "v1"

    settings_store.set_setting(db, KEY, "v2")
    db.expire_all()
    rows = db.query(Setting).filter(Setting.key == KEY).all()
    assert len(rows) == 1 and rows[0].value == "v2"
    assert settings_store.get_setting(db, KEY) == "v2"


def test_set_setting_persists_across_sessions(db):
    settings_store.set_setting(db, KEY, "persisted")
    other = SessionLocal()
    try:
        assert settings_store.get_setting(other, KEY) == "persisted"
    finally:
        other.close()


def test_delete_setting_removes_row_and_restores_fallback(db, monkeypatch):
    monkeypatch.delenv(KEY.upper(), raising=False)
    settings_store.set_setting(db, KEY, "v1")
    settings_store.delete_setting(db, KEY)
    db.expire_all()
    assert db.query(Setting).filter(Setting.key == KEY).count() == 0
    assert settings_store.get_setting(db, KEY, "dflt") == "dflt"
    settings_store.delete_setting(db, KEY)  # deleting a missing key is a no-op


# ── coolify_sync ────────────────────────────────────────────────────────────
@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setattr(coolify_sync, "COOLIFY_BASE_URL", BASE)
    monkeypatch.setattr(coolify_sync, "COOLIFY_TOKEN", "tok-123")


@pytest.fixture
def project_db():
    s = SessionLocal()
    s.query(Project).delete()
    s.commit()
    try:
        yield s
    finally:
        s.rollback()
        s.query(Project).delete()
        s.commit()
        s.close()


def _mock_sync(apps=(), servers=(), projects=(), details=None):
    respx.get(f"{BASE}/api/v1/applications").mock(return_value=httpx.Response(200, json=list(apps)))
    respx.get(f"{BASE}/api/v1/servers").mock(return_value=httpx.Response(200, json=list(servers)))
    respx.get(f"{BASE}/api/v1/projects").mock(return_value=httpx.Response(200, json=list(projects)))
    for uuid, detail in (details or {}).items():
        respx.get(f"{BASE}/api/v1/projects/{uuid}").mock(return_value=httpx.Response(200, json=detail))


def test_sync_ignores_environments_without_id_or_unnamed_projects(configured, project_db):
    apps = [
        {"uuid": "a1", "name": "app-one", "environment_id": 1},
        {"uuid": "a2", "name": "app-two", "environment_id": 2},
    ]
    projects = [{"uuid": "p1"}, {"uuid": "p2"}]
    details = {
        # env without id is skipped; env 1 still maps
        "p1": {"name": "Named", "environments": [{"name": "no-id"}, {"id": 1}]},
        # project without a name contributes no mapping for env 2
        "p2": {"environments": [{"id": 2}]},
    }
    with respx.mock:
        _mock_sync(apps=apps, projects=projects, details=details)
        result = _run(coolify_sync.sync_projects(project_db))
    assert sorted(result["created"]) == ["app-one", "app-two"]
    project_db.expire_all()
    names = {p.name: p.coolify_project_name for p in project_db.query(Project).all()}
    assert names == {"app-one": "Named", "app-two": None}


def test_sync_skips_apps_and_servers_without_uuid(configured, project_db):
    apps = [{"name": "nameless-uuid"}, {"uuid": "", "id": "", "name": ""}]
    servers = [{"name": "srv-without-uuid"}, {}]
    with respx.mock:
        _mock_sync(apps=apps, servers=servers)
        result = _run(coolify_sync.sync_projects(project_db))
    assert result == {"created": [], "updated": [], "skipped": []}
    assert project_db.query(Project).count() == 0


def test_sync_uses_uuid_as_name_when_name_missing(configured, project_db):
    with respx.mock:
        _mock_sync(apps=[{"uuid": "only-uuid"}], servers=[{"uuid": "srv-only"}])
        result = _run(coolify_sync.sync_projects(project_db))
    assert sorted(result["created"]) == ["only-uuid", "srv-only (server)"]


def test_sync_updates_project_name_when_coolify_project_renamed(configured, project_db):
    project_db.add(Project(name="web", coolify_uuid="a1", coolify_project_name="Old"))
    project_db.commit()
    with respx.mock:
        _mock_sync(
            apps=[{"uuid": "a1", "name": "web", "environment_id": 3}],
            projects=[{"uuid": "p"}],
            details={"p": {"name": "New", "environments": [{"id": 3}]}},
        )
        result = _run(coolify_sync.sync_projects(project_db))
    assert result == {"created": [], "updated": ["web"], "skipped": []}
    project_db.expire_all()
    assert project_db.query(Project).filter(Project.coolify_uuid == "a1").one().coolify_project_name == "New"


def test_sync_rolls_back_and_reraises_when_commit_fails(configured, project_db, monkeypatch):
    def failing_commit():
        raise RuntimeError("disk full")

    rollbacks = []
    real_rollback = project_db.rollback

    def tracking_rollback():
        rollbacks.append(True)
        real_rollback()

    monkeypatch.setattr(project_db, "commit", failing_commit)
    monkeypatch.setattr(project_db, "rollback", tracking_rollback)
    with respx.mock:
        _mock_sync(apps=[{"uuid": "a1", "name": "web"}], servers=[{"uuid": "s1", "name": "host"}])
        with pytest.raises(RuntimeError, match="disk full"):
            _run(coolify_sync.sync_projects(project_db))
    assert rollbacks == [True]
    monkeypatch.undo()
    # Pending inserts were discarded, nothing persisted.
    check = SessionLocal()
    try:
        assert check.query(Project).count() == 0
    finally:
        check.close()


# ── coolify_sync.get_deployment_info ────────────────────────────────────────
DEPLOY_URL = f"{BASE}/api/v1/deployments/dep-1"


@pytest.mark.parametrize("base, token", [("", "tok"), (BASE, "")])
def test_get_deployment_info_unconfigured_returns_none_without_request(monkeypatch, base, token):
    monkeypatch.setattr(coolify_sync, "COOLIFY_BASE_URL", base)
    monkeypatch.setattr(coolify_sync, "COOLIFY_TOKEN", token)
    with respx.mock:  # no routes: any request would fail the test
        assert _run(coolify_sync.get_deployment_info("dep-1")) is None


def test_get_deployment_info_empty_uuid_returns_none(configured):
    with respx.mock:
        assert _run(coolify_sync.get_deployment_info("")) is None


def test_get_deployment_info_returns_commit_and_image_tag(configured):
    with respx.mock:
        route = respx.get(DEPLOY_URL).mock(return_value=httpx.Response(
            200, json={"commit": " abc123 ", "docker_registry_image_tag": " v1.2 "}))
        assert _run(coolify_sync.get_deployment_info("dep-1")) == {"commit": "abc123", "image_tag": "v1.2"}
    assert route.calls.last.request.headers["Authorization"] == "Bearer tok-123"


@pytest.mark.parametrize("commit", ["HEAD", "head", "", None])
def test_get_deployment_info_symbolic_or_missing_commit_is_none(configured, commit):
    with respx.mock:
        respx.get(DEPLOY_URL).mock(return_value=httpx.Response(200, json={"commit": commit}))
        assert _run(coolify_sync.get_deployment_info("dep-1")) == {"commit": None, "image_tag": ""}


@pytest.mark.parametrize(
    "mock_kwargs",
    [
        {"return_value": httpx.Response(500, json={})},
        {"side_effect": httpx.ConnectError("down")},
    ],
    ids=["http-500", "connect-error"],
)
def test_get_deployment_info_failure_returns_none_and_warns(configured, caplog, mock_kwargs):
    with respx.mock:
        respx.get(DEPLOY_URL).mock(**mock_kwargs)
        with caplog.at_level(logging.WARNING, logger="app.services.coolify_sync"):
            assert _run(coolify_sync.get_deployment_info("dep-1")) is None
    assert any("deployment fetch failed deployment=dep-1" in r.getMessage() for r in caplog.records)
