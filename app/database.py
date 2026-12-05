import os
import sqlite3
from pathlib import Path

from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from .config import get_settings

DATABASE_URL = get_settings().database_url


def check_sqlite_path(url: str) -> None:
    """Fail fast with a clear message if a SQLite file's directory is missing.

    Without this, SQLite only says "unable to open database file" deep inside a
    traceback — the most common first-run error outside Docker.
    """
    parsed = make_url(url)
    if not parsed.drivername.startswith("sqlite"):
        return
    database = parsed.database
    if not database or database == ":memory:":
        return
    directory = os.path.dirname(os.path.abspath(database))
    if not os.path.isdir(directory):
        safe_url = parsed.render_as_string(hide_password=True)
        raise RuntimeError(
            f"SQLite directory {directory!r} does not exist (DATABASE_URL={safe_url!r}). "
            "Create it, or point DATABASE_URL elsewhere, e.g. for local development: "
            "DATABASE_URL=sqlite:///./notify-proxy.db"
        )


check_sqlite_path(DATABASE_URL)

def _sqlite_file(url: str) -> str | None:
    """Absolute path of the SQLite file behind ``url``, or None for other databases."""
    parsed = make_url(url)
    database = parsed.database
    if not parsed.drivername.startswith("sqlite") or not database or database == ":memory:":
        return None
    return os.path.abspath(database)


# SQLAlchemy's defaults, spelled out so tests can exhaust the pool on purpose.
POOL_SIZE = 5
POOL_MAX_OVERFLOW = 10

# Below the compose healthcheck timeout (3 s), so a busy database answers
# "unhealthy" instead of the probe itself timing out.
HEALTH_TIMEOUT_SECONDS = 2


def check_database(url: str) -> None:
    """Raise if the database at ``url`` cannot answer a query right now.

    For a SQLite file the probe opens its own short-lived connection instead
    of using the pool: a pooled connection keeps a deleted file readable, and
    waiting for a free pool slot can outlast the healthcheck. ``mode=rw``
    refuses to create a missing file, and querying ``projects`` fails on a
    file that exists but was never migrated (e.g. a recreated empty volume).
    """
    path = _sqlite_file(url)
    if path is None:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return
    uri = f"{Path(path).as_uri()}?mode=rw"
    conn = sqlite3.connect(uri, uri=True, timeout=HEALTH_TIMEOUT_SECONDS)
    try:
        conn.execute("SELECT 1 FROM projects LIMIT 1").fetchall()
    finally:
        conn.close()


_sqlite = DATABASE_URL.startswith("sqlite")
engine = create_engine(
    DATABASE_URL,
    connect_args={"check_same_thread": False, "timeout": 30} if _sqlite else {},
    pool_pre_ping=True,
    pool_size=POOL_SIZE,
    max_overflow=POOL_MAX_OVERFLOW,
)

if _sqlite:
    @event.listens_for(engine, "connect")
    def _set_sqlite_pragmas(conn, _):
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


class Base(DeclarativeBase):
    pass


def get_db():
    db = SessionLocal()
    try:
        yield db
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
