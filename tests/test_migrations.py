"""Schema migrations (Alembic, app/migrations/).

Every database shape the app has produced must reach the model schema:
an empty file, the oldest shape the old `ALTER TABLE ... ADD COLUMN` list
upgraded from, and a database that `create_all` built on main before Alembic.
The legacy shapes are frozen SQL on purpose: they describe databases that
exist in the field and must not follow later model changes.

Each test migrates its own SQLite file in-process; one child-process test
covers the real start-up path through `app.main` and the app engine.
"""
import contextlib
import io
import os
import sqlite3
import subprocess
import sys
import textwrap

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError

import app.models  # noqa: F401  (registers every table on Base.metadata)
from app.database import Base
from app.migrations import alembic_config, locked_connection, upgrade_to_head
from tests.child_coverage import coverage_env

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HEAD = ScriptDirectory.from_config(alembic_config()).get_current_head()

# The oldest shape: only the columns that are not in the old ALTER list, and
# none of the tables added later (users, audit_log).
_OLDEST_SCHEMA = """
CREATE TABLE settings ("key" VARCHAR(128) NOT NULL PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE bots (id INTEGER NOT NULL PRIMARY KEY, name VARCHAR(128) NOT NULL UNIQUE,
    type VARCHAR(8) NOT NULL, telegram_bot_token TEXT, ntfy_url TEXT, ntfy_token TEXT);
CREATE TABLE projects (id INTEGER NOT NULL PRIMARY KEY, name VARCHAR(128) NOT NULL UNIQUE,
    token VARCHAR(64) NOT NULL UNIQUE, created_at DATETIME);
CREATE TABLE destinations (id INTEGER NOT NULL PRIMARY KEY,
    project_id INTEGER NOT NULL REFERENCES projects (id), type VARCHAR(8) NOT NULL,
    enabled BOOLEAN, telegram_chat_id TEXT, telegram_bot_token TEXT, ntfy_url TEXT,
    ntfy_token TEXT);
"""

# What `Base.metadata.create_all` built on main (9a6c580), without alembic_version.
_MAIN_SCHEMA = """
CREATE TABLE settings ("key" VARCHAR(128) NOT NULL, value TEXT NOT NULL, PRIMARY KEY ("key"));
CREATE TABLE users (id INTEGER NOT NULL, provider VARCHAR(32) NOT NULL,
    provider_sub VARCHAR(255) NOT NULL, email VARCHAR(320), name VARCHAR(255),
    role VARCHAR(16) NOT NULL, status VARCHAR(16) NOT NULL, created_at DATETIME NOT NULL,
    last_login DATETIME, PRIMARY KEY (id),
    CONSTRAINT uq_provider_sub UNIQUE (provider, provider_sub));
CREATE TABLE projects (id INTEGER NOT NULL, name VARCHAR(128) NOT NULL,
    token VARCHAR(64) NOT NULL, created_at DATETIME NOT NULL, coolify_uuid VARCHAR(128),
    coolify_project_name VARCHAR(256), is_default BOOLEAN NOT NULL,
    filter_mode VARCHAR(11) NOT NULL, coolify_server_uuid VARCHAR(128),
    event_filter VARCHAR(64) NOT NULL, PRIMARY KEY (id), UNIQUE (name), UNIQUE (token),
    UNIQUE (coolify_uuid), UNIQUE (coolify_server_uuid));
CREATE TABLE audit_log (id INTEGER NOT NULL, created_at DATETIME NOT NULL,
    actor VARCHAR(255) NOT NULL, action VARCHAR(64) NOT NULL, project_id INTEGER,
    project_name VARCHAR(128), PRIMARY KEY (id));
CREATE TABLE bots (id INTEGER NOT NULL, name VARCHAR(128) NOT NULL, type VARCHAR(10) NOT NULL,
    telegram_bot_token TEXT, ntfy_url TEXT, ntfy_token TEXT, mattermost_url TEXT,
    mattermost_token TEXT, mattermost_team TEXT, slack_url TEXT, discord_url TEXT,
    smtp_host TEXT, smtp_port INTEGER, smtp_user TEXT, smtp_password TEXT, smtp_from TEXT,
    smtp_use_tls BOOLEAN NOT NULL, owner_id INTEGER, visibility VARCHAR(16) NOT NULL,
    PRIMARY KEY (id), UNIQUE (name), FOREIGN KEY(owner_id) REFERENCES users (id));
CREATE TABLE destinations (id INTEGER NOT NULL, project_id INTEGER NOT NULL, bot_id INTEGER,
    type VARCHAR(10) NOT NULL, enabled BOOLEAN NOT NULL, filter_mode VARCHAR(11),
    event_filter VARCHAR(64), last_test_ok BOOLEAN, telegram_chat_id TEXT,
    telegram_chat_label TEXT, ntfy_topic TEXT, ntfy_priority INTEGER, mattermost_target TEXT,
    mattermost_channel_id TEXT, email_to TEXT, owner_id INTEGER,
    visibility VARCHAR(16) NOT NULL, telegram_bot_token TEXT, ntfy_url TEXT, ntfy_token TEXT,
    PRIMARY KEY (id), FOREIGN KEY(project_id) REFERENCES projects (id),
    FOREIGN KEY(bot_id) REFERENCES bots (id), FOREIGN KEY(owner_id) REFERENCES users (id));
"""


@contextlib.contextmanager
def _sqlite(db_file):
    """A plain sqlite3 connection that commits on success and is always closed."""
    conn = sqlite3.connect(db_file)
    try:
        with conn:
            yield conn
    finally:
        conn.close()


@pytest.fixture
def db_file(tmp_path):
    return tmp_path / "migrate.db"


@pytest.fixture
def engine(db_file):
    eng = create_engine(f"sqlite:///{db_file.as_posix()}")
    yield eng
    eng.dispose()


def _load(db_file, schema: str, *inserts: str) -> None:
    with _sqlite(db_file) as conn:
        conn.executescript(schema)
        for statement in inserts:
            conn.execute(statement)


def _version(db_file) -> list[str]:
    # A separate connection: proves the revision was committed.
    with _sqlite(db_file) as conn:
        return [row[0] for row in conn.execute("SELECT version_num FROM alembic_version")]


def _assert_model_columns(engine) -> None:
    inspector = inspect(engine)
    assert set(inspector.get_table_names()) == set(Base.metadata.tables) | {"alembic_version"}
    for name, table in Base.metadata.tables.items():
        actual = {column["name"] for column in inspector.get_columns(name)}
        assert actual == set(table.columns.keys()), name


def _assert_coolify_uuids_unique(engine) -> None:
    for column in ("coolify_uuid", "coolify_server_uuid"):
        with engine.begin() as conn:
            conn.execute(text(
                f"INSERT INTO projects (name, token, created_at, is_default, filter_mode, "
                f"event_filter, {column}) VALUES ('u1-{column}', 't1-{column}', "
                f"CURRENT_TIMESTAMP, 0, 'all', 'all', 'same-{column}')"
            ))
        with pytest.raises(IntegrityError), engine.begin() as conn:
            conn.execute(text(
                f"INSERT INTO projects (name, token, created_at, is_default, filter_mode, "
                f"event_filter, {column}) VALUES ('u2-{column}', 't2-{column}', "
                f"CURRENT_TIMESTAMP, 0, 'all', 'all', 'same-{column}')"
            ))


def test_empty_database_gets_exactly_the_model_schema(engine, db_file):
    upgrade_to_head(engine)

    assert _version(db_file) == [HEAD]
    with engine.connect() as conn:
        context = MigrationContext.configure(conn, opts={"compare_server_default": True})
        diff = compare_metadata(context, Base.metadata)
    assert diff == []  # also fails when a model change ships without a revision


def test_oldest_schema_is_upgraded_to_the_model_with_unique_uuids(engine, db_file):
    _load(
        db_file, _OLDEST_SCHEMA,
        "INSERT INTO projects (id, name, token) VALUES (1, 'legacy', 'tok-legacy')",
        "INSERT INTO bots (id, name, type, telegram_bot_token) VALUES (1, 'b', 'telegram', 'x')",
        "INSERT INTO destinations (id, project_id, type, enabled, telegram_chat_id)"
        " VALUES (1, 1, 'telegram', 1, '42')",
        "INSERT INTO settings VALUES ('k', 'v')",
    )

    upgrade_to_head(engine)

    assert _version(db_file) == [HEAD]
    _assert_model_columns(engine)
    _assert_coolify_uuids_unique(engine)
    with engine.connect() as conn:
        project = conn.execute(text(
            "SELECT name, token, is_default, filter_mode, event_filter FROM projects WHERE id = 1"
        )).one()
        bot = conn.execute(text(
            "SELECT name, telegram_bot_token, smtp_use_tls, visibility FROM bots")).one()
        destination = conn.execute(text(
            "SELECT telegram_chat_id, visibility, bot_id FROM destinations")).one()
        setting = conn.execute(text("SELECT key, value FROM settings")).one()
    # Existing rows survive and pick up the column defaults of the old DDL.
    assert tuple(project) == ("legacy", "tok-legacy", 0, "all", "all")
    assert tuple(bot) == ("b", "x", 1, "private")
    assert tuple(destination) == ("42", "private", None)
    assert tuple(setting) == ("k", "v")


def test_database_from_main_keeps_its_data_and_gets_no_extra_index(engine, db_file):
    _load(
        db_file, _MAIN_SCHEMA,
        "INSERT INTO projects (id, name, token, created_at, coolify_uuid, is_default,"
        " filter_mode, event_filter) VALUES (1, 'p', 'tok', '2026-01-01', 'app-1', 1,"
        " 'errors_only', 'deployment')",
        "INSERT INTO users (id, provider, provider_sub, role, status, created_at)"
        " VALUES (1, 'github', '7', 'admin', 'approved', '2026-01-01')",
    )

    upgrade_to_head(engine)

    assert _version(db_file) == [HEAD]
    _assert_model_columns(engine)
    # The inline UNIQUE from create_all already covers the UUIDs.
    assert inspect(engine).get_indexes("projects") == []
    _assert_coolify_uuids_unique(engine)
    with engine.connect() as conn:
        rows = conn.execute(text(
            "SELECT name, coolify_uuid, is_default, filter_mode, event_filter FROM projects"
            " WHERE id = 1")).all()
        users = conn.execute(text("SELECT provider_sub, role FROM users")).all()
    assert [tuple(r) for r in rows] == [("p", "app-1", 1, "errors_only", "deployment")]
    assert [tuple(u) for u in users] == [("7", "admin")]


def test_create_all_database_is_adopted(engine, db_file):
    # Test modules build their schema with create_all; the app may start later.
    Base.metadata.create_all(engine)

    upgrade_to_head(engine)

    assert _version(db_file) == [HEAD]


def test_second_start_is_a_no_op(engine, db_file):
    _load(db_file, _OLDEST_SCHEMA,
          "INSERT INTO projects (id, name, token) VALUES (1, 'legacy', 'tok')")
    upgrade_to_head(engine)
    with _sqlite(db_file) as conn:
        schema_before = sorted(conn.execute("SELECT type, name, sql FROM sqlite_master"))

    upgrade_to_head(engine)

    assert _version(db_file) == [HEAD]
    with _sqlite(db_file) as conn:
        assert sorted(conn.execute("SELECT type, name, sql FROM sqlite_master")) == schema_before
        assert conn.execute("SELECT COUNT(*) FROM projects").fetchone() == (1,)


def test_duplicate_uuids_stop_the_upgrade_without_deleting_data(engine, db_file):
    _load(
        db_file, _OLDEST_SCHEMA,
        "INSERT INTO projects (id, name, token) VALUES (1, 'one', 't1')",
        "INSERT INTO projects (id, name, token) VALUES (2, 'two', 't2')",
        "INSERT INTO projects (id, name, token) VALUES (3, 'three', 't3')",
    )
    # The old ALTER list added the columns without UNIQUE, so duplicates fit.
    with _sqlite(db_file) as conn:
        conn.execute("ALTER TABLE projects ADD COLUMN coolify_uuid TEXT")
        conn.execute("ALTER TABLE projects ADD COLUMN coolify_server_uuid TEXT")
        conn.execute("UPDATE projects SET coolify_uuid = 'app-x' WHERE id IN (1, 2)")
        conn.execute("UPDATE projects SET coolify_server_uuid = 'srv-y' WHERE id IN (2, 3)")

    with pytest.raises(RuntimeError) as exc:
        upgrade_to_head(engine)

    message = str(exc.value)
    assert "coolify_uuid='app-x' is used by projects #1 'one', #2 'two'" in message
    assert "coolify_server_uuid='srv-y' is used by projects #2 'two', #3 'three'" in message
    assert "Nothing was deleted" in message
    # One transaction: the baseline's tables and columns are rolled back too.
    with _sqlite(db_file) as conn:
        assert conn.execute("SELECT COUNT(*) FROM projects").fetchone() == (3,)
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        columns = {row[1] for row in conn.execute("PRAGMA table_info(projects)")}
    assert tables == {"settings", "bots", "projects", "destinations"}
    assert columns == {"id", "name", "token", "created_at", "coolify_uuid", "coolify_server_uuid"}

    # The operator resolves the conflict; the next start completes.
    with _sqlite(db_file) as conn:
        conn.execute("UPDATE projects SET coolify_uuid = NULL WHERE id = 2")
        conn.execute("UPDATE projects SET coolify_server_uuid = NULL WHERE id = 3")
    upgrade_to_head(engine)

    assert _version(db_file) == [HEAD]
    _assert_model_columns(engine)
    _assert_coolify_uuids_unique(engine)


def test_downgrade_drops_only_what_0002_added(engine, db_file):
    _load(db_file, _OLDEST_SCHEMA)
    upgrade_to_head(engine)
    assert {ix["name"] for ix in inspect(engine).get_indexes("projects")} == {
        "uq_projects_coolify_uuid", "uq_projects_coolify_server_uuid"}

    with locked_connection(engine) as conn:
        command.downgrade(alembic_config(conn), "0001_baseline")

    assert inspect(engine).get_indexes("projects") == []
    assert _version(db_file) == ["0001_baseline"]


def test_downgrade_of_a_fresh_database_keeps_the_inline_unique(engine, db_file):
    upgrade_to_head(engine)

    with locked_connection(engine) as conn:  # nothing of 0002 to drop
        command.downgrade(alembic_config(conn), "0001_baseline")

    _assert_coolify_uuids_unique(engine)


def test_baseline_refuses_to_downgrade_and_keeps_the_data(engine, db_file):
    _load(db_file, _OLDEST_SCHEMA, "INSERT INTO projects (id, name, token) VALUES (1, 'keep', 't')")
    upgrade_to_head(engine)

    with pytest.raises(RuntimeError, match="would drop every table"), locked_connection(engine) as conn:
        command.downgrade(alembic_config(conn), "base")

    assert _version(db_file) == [HEAD]  # the whole downgrade was rolled back
    with _sqlite(db_file) as conn:
        assert conn.execute("SELECT name FROM projects").fetchall() == [("keep",)]


def test_column_level_unique_is_recognised(engine, db_file):
    # `coolify_uuid ... UNIQUE` on the column is only visible as an auto index.
    _load(db_file, _OLDEST_SCHEMA)
    with _sqlite(db_file) as conn:
        conn.execute("ALTER TABLE projects RENAME TO old_projects")
        conn.execute(
            "CREATE TABLE projects (id INTEGER NOT NULL PRIMARY KEY, name VARCHAR(128) NOT NULL UNIQUE,"
            " token VARCHAR(64) NOT NULL UNIQUE, created_at DATETIME,"
            " coolify_uuid VARCHAR(128) UNIQUE, coolify_server_uuid VARCHAR(128) UNIQUE)"
        )
        conn.execute("DROP TABLE old_projects")

    upgrade_to_head(engine)

    assert inspect(engine).get_indexes("projects") == []
    _assert_coolify_uuids_unique(engine)


def test_cli_without_connection_uses_the_app_engine():
    # `alembic current` from the shell: env.py falls back to app.database.engine.
    from app.database import engine as app_engine

    upgrade_to_head(app_engine)
    config = alembic_config()
    config.stdout = io.StringIO()
    command.current(config)

    assert HEAD in config.stdout.getvalue()


def test_newer_revision_in_the_database_is_left_alone(engine, db_file, caplog):
    # An image rollback: the database was migrated by a newer release.
    upgrade_to_head(engine)
    with _sqlite(db_file) as conn:
        conn.execute("UPDATE alembic_version SET version_num = '9999_future'")

    with caplog.at_level("WARNING", logger="app.migrations"):
        upgrade_to_head(engine)

    assert _version(db_file) == ["9999_future"]
    assert "9999_future" in caplog.text and "Skipping the schema upgrade" in caplog.text


def test_offline_sql_mode_is_refused():
    with pytest.raises(SystemExit) as exc:
        command.upgrade(alembic_config(), "head", sql=True)
    assert "not supported" in str(exc.value)


# Startup guards in app.main would stop the child before it migrates.
_AUTH_VARS = ("OAUTH_ENABLED_PROVIDERS", "PROXY_AUTH_ENABLED", "SESSION_SECRET")


def _child_env(tmp_path, db_file) -> dict:
    env = {k: v for k, v in os.environ.items() if k not in _AUTH_VARS}
    env["DATABASE_URL"] = f"sqlite:///{db_file.as_posix()}"
    env.update(coverage_env(tmp_path))
    return env


def test_concurrent_starts_migrate_once(tmp_path):
    # Several workers or an overlapping deploy start against one database.
    db_file = tmp_path / "shared.db"
    _load(db_file, _MAIN_SCHEMA)
    # Already in WAL mode, as every database is after the app's first start.
    # Otherwise the children race on the journal-mode switch in the connect
    # listener of app.database (SQLite raises "database is locked" there
    # without honouring the busy timeout), which is not what this test is about.
    with _sqlite(db_file) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
    script = "from app.database import engine; from app.migrations import upgrade_to_head; upgrade_to_head(engine)"
    children = [
        subprocess.Popen([sys.executable, "-c", script], cwd=ROOT, env=_child_env(tmp_path, db_file),
                         stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        for _ in range(4)
    ]
    results = [child.communicate(timeout=60) for child in children]

    assert [child.returncode for child in children] == [0, 0, 0, 0], results
    assert _version(db_file) == [HEAD]


def test_app_start_migrates_through_the_wal_engine(tmp_path):
    db_file = tmp_path / "child.db"
    _load(db_file, _OLDEST_SCHEMA,
          "INSERT INTO projects (id, name, token) VALUES (1, 'legacy', 'tok')")
    env = _child_env(tmp_path, db_file)
    script = textwrap.dedent("""
        from sqlalchemy import text
        import app.main
        from app.database import engine
        with engine.connect() as conn:
            print(conn.execute(text("PRAGMA journal_mode")).scalar())
    """)

    for _ in range(2):  # second start: nothing left to do
        result = subprocess.run(
            [sys.executable, "-c", script],
            cwd=ROOT, env=env, capture_output=True, text=True, timeout=60,
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "wal"
    assert _version(db_file) == [HEAD]


# ── 0003: generic audit targets (RFC 0013) ──────────────────────────────────
_REV_0002 = "0002_project_coolify_unique"
_OLD_AUDIT_COLUMNS = ["id", "created_at", "actor", "action", "project_id", "project_name"]


def _audit_columns(engine) -> list[str]:
    return [column["name"] for column in inspect(engine).get_columns("audit_log")]


def test_0003_moves_old_audit_rows_to_project_targets(engine, db_file):
    """RFC 0013 AC 17."""
    with locked_connection(engine) as conn:
        command.upgrade(alembic_config(conn), _REV_0002)
    with _sqlite(db_file) as conn:
        conn.execute("INSERT INTO audit_log (id, created_at, actor, action, project_id, project_name)"
                     " VALUES (1, '2026-01-01 10:00:00', 'admin', 'project.token_regenerated', 1, 'p')")
        conn.execute("INSERT INTO audit_log (id, created_at, actor, action, project_id, project_name)"
                     " VALUES (2, '2026-01-02 10:00:00', 'bob', 'project.token_regenerated', NULL, NULL)")

    upgrade_to_head(engine)

    assert _version(db_file) == [HEAD]
    _assert_model_columns(engine)
    assert "project_id" not in _audit_columns(engine) and "project_name" not in _audit_columns(engine)
    with engine.connect() as conn:
        rows = conn.execute(text(
            "SELECT id, created_at, actor, actor_id, action, target_type, target_id, target_name, detail"
            " FROM audit_log ORDER BY id")).all()
    assert [tuple(r) for r in rows] == [
        (1, "2026-01-01 10:00:00", "admin", None, "project.token_regenerated", "project", 1, "p", None),
        (2, "2026-01-02 10:00:00", "bob", None, "project.token_regenerated", "project", None, None, None),
    ]


def test_0003_downgrade_restores_the_old_shape(engine, db_file):
    """RFC 0013 AC 18."""
    upgrade_to_head(engine)
    with _sqlite(db_file) as conn:
        conn.execute("INSERT INTO audit_log (id, created_at, actor, actor_id, action, target_type, target_id,"
                     " target_name, detail) VALUES (1, '2026-01-01', 'alice', 3, 'project.updated', 'project',"
                     " 7, 'p', 'filter_mode')")
        conn.execute("INSERT INTO audit_log (id, created_at, actor, actor_id, action, target_type, target_id,"
                     " target_name, detail) VALUES (2, '2026-01-02', 'system', NULL, 'bot.deleted', 'bot',"
                     " 9, 'b', NULL)")

    with locked_connection(engine) as conn:
        command.downgrade(alembic_config(conn), _REV_0002)

    assert _version(db_file) == [_REV_0002]
    assert _audit_columns(engine) == _OLD_AUDIT_COLUMNS
    with engine.connect() as conn:
        rows = conn.execute(text("SELECT * FROM audit_log ORDER BY id")).all()
    assert [tuple(r) for r in rows] == [
        (1, "2026-01-01", "alice", "project.updated", 7, "p"),
        (2, "2026-01-02", "system", "bot.deleted", None, None),
    ]
