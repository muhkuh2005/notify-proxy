"""The app must refuse to boot with an unset or default admin password."""
import os
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _import_app_with(password_env: dict) -> subprocess.CompletedProcess:
    # Own SQLite file: the child runs create_all/ALTERs and must not contend
    # with connections the parent test session holds open.
    with tempfile.TemporaryDirectory(prefix="notify-proxy-guard-") as db_dir:
        env = {**os.environ, "DATABASE_URL": f"sqlite:///{db_dir}/guard.db"}
        env.update(password_env)
        return subprocess.run(
            [sys.executable, "-c", "import app.main"],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
        )


def test_rejects_changeme():
    result = _import_app_with({"ADMIN_PASSWORD": "changeme"})
    assert result.returncode != 0
    assert "ADMIN_PASSWORD" in result.stderr


def test_rejects_empty():
    result = _import_app_with({"ADMIN_PASSWORD": ""})
    assert result.returncode != 0
    assert "ADMIN_PASSWORD" in result.stderr


def test_accepts_strong_password():
    result = _import_app_with({"ADMIN_PASSWORD": "a-strong-secret"})
    assert result.returncode == 0, result.stderr
