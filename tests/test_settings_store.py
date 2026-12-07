"""Runtime settings (app.services.settings_store): a database row wins over the
environment variable of the same (upper-cased) name, which wins over the default.
"""
import pytest

from app.database import SessionLocal, engine
from app.migrations import upgrade_to_head
from app.models import Setting
from app.services import settings_store

upgrade_to_head(engine)

KEY = "settings_store_test_key"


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


def test_get_setting_falls_back_to_env_then_default(db, override_settings):
    override_settings(env={})
    assert settings_store.get_setting(db, KEY) == ""
    assert settings_store.get_setting(db, KEY, "dflt") == "dflt"
    override_settings(env={KEY.upper(): "from-env"})
    assert settings_store.get_setting(db, KEY, "dflt") == "from-env"


def test_set_setting_inserts_then_updates_and_db_wins_over_env(db, override_settings):
    override_settings(env={KEY.upper(): "from-env"})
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


def test_delete_setting_removes_row_and_restores_fallback(db, override_settings):
    override_settings(env={})
    settings_store.set_setting(db, KEY, "v1")
    settings_store.delete_setting(db, KEY)
    db.expire_all()
    assert db.query(Setting).filter(Setting.key == KEY).count() == 0
    assert settings_store.get_setting(db, KEY, "dflt") == "dflt"
    settings_store.delete_setting(db, KEY)  # deleting a missing key is a no-op
