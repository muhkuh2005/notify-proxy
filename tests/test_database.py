"""Startup guard for the SQLite location.

The default DATABASE_URL points at the Docker volume (`/data`). Outside the
container that directory usually does not exist, and SQLite only reports
"unable to open database file". The guard turns this into an actionable error.
"""
import pytest

from app.database import check_sqlite_path


def test_missing_sqlite_directory_names_path_and_fix(tmp_path):
    missing = tmp_path / "nope"
    url = f"sqlite:///{missing}/notify-proxy.db"

    with pytest.raises(RuntimeError) as exc:
        check_sqlite_path(url)

    message = str(exc.value)
    assert str(missing) in message
    assert "DATABASE_URL" in message


def test_existing_sqlite_directory_passes(tmp_path):
    check_sqlite_path(f"sqlite:///{tmp_path}/notify-proxy.db")


@pytest.mark.parametrize(
    "url",
    [
        "sqlite://",
        "sqlite:///:memory:",
        "postgresql://user@localhost/db",
    ],
)
def test_non_file_urls_are_ignored(url):
    check_sqlite_path(url)


def test_error_message_hides_database_password(tmp_path):
    missing = tmp_path / "nope"
    url = f"sqlite+pysqlcipher://:s3cret-passphrase@/{missing}/notify-proxy.db"

    with pytest.raises(RuntimeError) as exc:
        check_sqlite_path(url)

    message = str(exc.value)
    assert "s3cret-passphrase" not in message
    assert "***" in message
