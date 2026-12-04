import os

from sqlalchemy import create_engine, event
from sqlalchemy.engine import make_url
from sqlalchemy.orm import DeclarativeBase, sessionmaker

DATABASE_URL = os.environ.get("DATABASE_URL", "sqlite:////data/notify-proxy.db")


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
