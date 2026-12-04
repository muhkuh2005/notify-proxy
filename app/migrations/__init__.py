"""Database schema migrations (Alembic).

The app upgrades its database to the newest revision on every start
(`upgrade_to_head`, called from `app.main`). The configuration is built in
code instead of an `alembic.ini`: the Docker image only contains `app/`, and
the database URL must come from `app.database` (DATABASE_URL, SQLite pragmas),
not from a second config file. The `alembic` CLI, used to write new
revisions, reads `[tool.alembic]` in `pyproject.toml`; see CONTRIBUTING.md.
"""
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from alembic.util import CommandError
from sqlalchemy.engine import Connection, Engine

MIGRATIONS_DIR = Path(__file__).resolve().parent

log = logging.getLogger(__name__)


def alembic_config(connection: Connection | None = None) -> Config:
    """Alembic config for this package; env.py uses `connection` if given."""
    config = Config()
    # configparser interpolation: a literal "%" in the path must be doubled.
    config.set_main_option("script_location", str(MIGRATIONS_DIR).replace("%", "%%"))
    if connection is not None:
        config.attributes["connection"] = connection
    return config


def _unknown_revisions(connection: Connection, config: Config) -> list[str]:
    """Revisions recorded in the database that this code base does not have."""
    script = ScriptDirectory.from_config(config)
    unknown = []
    for revision in MigrationContext.configure(connection).get_current_heads():
        try:
            script.get_revision(revision)
        except CommandError:
            unknown.append(revision)
    return unknown


@contextmanager
def locked_connection(engine: Engine) -> Iterator[Connection]:
    """A connection whose work is one transaction, committed on success.

    On SQLite it starts with `BEGIN IMMEDIATE`: pysqlite would otherwise
    commit each DDL statement on its own, so a failed revision would leave
    half its changes behind, and two processes migrating at once would race.
    With the write lock the second one waits (busy timeout) and then finds
    nothing left to do. This assumes the database is already in WAL mode or
    not contended while the connect listener of `app.database` switches it.
    """
    with engine.connect() as connection:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        yield connection
        connection.commit()


def upgrade_to_head(engine: Engine) -> None:
    """Bring the database behind `engine` to the newest revision.

    A database already migrated by a newer release (an image rollback) is
    left alone with a warning instead of refusing to start.
    """
    with locked_connection(engine) as connection:
        config = alembic_config(connection)
        unknown = _unknown_revisions(connection, config)
        if unknown:
            log.warning(
                "Database schema is at revision %s, which this release does not know "
                "(written by a newer release?). Skipping the schema upgrade.",
                ", ".join(unknown),
            )
        else:
            command.upgrade(config, "head")
