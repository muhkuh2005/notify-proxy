import os
import sqlite3
from pathlib import Path

from sqlalchemy import URL, Engine, create_engine, event, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from .config import get_settings

DATABASE_URL = get_settings().database_url


def sqlite_file_path(url: str | URL) -> str | None:
    """Absolute path of the plain SQLite file behind ``url``, else None.

    None for other databases, in-memory SQLite and URI-style URLs
    (``?uri=true``), whose ``database`` part the driver parses itself.
    """
    parsed = make_url(url)
    database = parsed.database
    if (
        not parsed.drivername.startswith("sqlite")
        or not database
        or database == ":memory:"
        or parsed.query.get("uri") == "true"
    ):
        return None
    return os.path.abspath(database)


def check_sqlite_path(url: str) -> None:
    """Fail fast with a clear message if a SQLite file's directory is missing.

    Without this, SQLite only says "unable to open database file" deep inside a
    traceback — the most common first-run error outside Docker.
    """
    path = sqlite_file_path(url)
    if path is None:
        return
    directory = os.path.dirname(path)
    if not os.path.isdir(directory):
        safe_url = make_url(url).render_as_string(hide_password=True)
        raise RuntimeError(
            f"SQLite directory {directory!r} does not exist (DATABASE_URL={safe_url!r}). "
            "Create it, or point DATABASE_URL elsewhere, e.g. for local development: "
            "DATABASE_URL=sqlite:///./notify-proxy.db"
        )


check_sqlite_path(DATABASE_URL)

_sqlite = DATABASE_URL.startswith("sqlite")
engine = create_engine(
    DATABASE_URL,
    connect_args={"check_same_thread": False, "timeout": 30} if _sqlite else {},
    pool_pre_ping=True,
)

if _sqlite:
    @event.listens_for(engine, "connect")
    def _set_sqlite_pragmas(conn, _):
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

HEALTH_QUERY = "SELECT 1 FROM projects LIMIT 1"
# A write that matches no row: SQLite opens a file it may only read in
# read-only mode without an error, and in WAL mode even BEGIN IMMEDIATE
# succeeds there; only a write statement raises SQLITE_READONLY.
HEALTH_WRITE_PROBE = "DELETE FROM projects WHERE 0"


def check_database(db_engine: Engine = engine) -> None:
    """Raise if ``db_engine``'s database cannot be read and written right now.

    For a plain SQLite file the probe opens its own short-lived connection
    instead of using the pool: a pooled connection keeps a deleted file
    readable, and waiting for a free pool slot can outlast the healthcheck.
    ``mode=rw`` refuses to create a missing file, and querying ``projects``
    fails on a file that was replaced by an empty one while the app runs.
    It then takes the write lock (``BEGIN IMMEDIATE``), runs a write that
    matches no row and rolls back, which fails with ``SQLITE_READONLY`` when
    the file or its directory is not writable. No data changes and the lock
    is released before returning.

    A database that is busy (another connection holds the write lock) counts
    as healthy: the probe does not wait for the lock and returns at once.

    Other databases (in-memory or URI-style SQLite, other drivers) go through
    the engine's pool, may wait for a free connection, and are only queried.
    """
    path = sqlite_file_path(db_engine.url)
    if path is None:
        with db_engine.connect() as conn:
            conn.execute(text(HEALTH_QUERY)).fetchall()
        return
    uri = f"{Path(path).as_uri()}?mode=rw"
    # timeout=0: never wait on a lock, so the probe stays far below the
    # compose healthcheck timeout (3 s); SQLITE_BUSY below means "healthy".
    # isolation_level=None: the driver adds no BEGIN/COMMIT of its own.
    conn = sqlite3.connect(uri, uri=True, timeout=0, isolation_level=None)
    try:
        conn.execute(HEALTH_QUERY).fetchall()
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(HEALTH_WRITE_PROBE)
        conn.execute("ROLLBACK")
    except sqlite3.OperationalError as exc:
        # Extended codes (e.g. SQLITE_BUSY_RECOVERY) keep the primary code in
        # the low byte.
        if exc.sqlite_errorcode & 0xFF != sqlite3.SQLITE_BUSY:
            raise
    finally:
        conn.close()  # also rolls back a transaction left open by an error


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
