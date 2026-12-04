"""docker-compose.yaml must pass through every setting the app reads.

Coolify only offers (and sets) the variables a compose file references, so a
setting missing from the `environment:` block silently never reaches the
container. This test collects the fixed variable names read in `app/` and
checks them against the `app` service's compose environment, so the two do
not drift apart again.

Recognised reads: `os.environ.get/[...]`, `os.getenv`, bare `environ`, a
name `env` or attribute `.env` (`Settings.env`, an os.environ copy),
`env_flag(env, "X")`, `OIDC_<NAME>_` reads via `prefix + "X"`, and
`get_setting(db, "x")` (falls back to the upper-cased env var).
"""
import ast
import dataclasses
import re
from pathlib import Path

from app.config import Settings

ROOT = Path(__file__).resolve().parent.parent
APP_DIR = ROOT / "app"
COMPOSE_FILE = ROOT / "docker-compose.yaml"

# Generic OIDC providers are configured via OIDC_<NAME>_<SUFFIX>; the compose
# file ships the "authentik" example, so every suffix must exist for it.
OIDC_EXAMPLE_PREFIX = "OIDC_AUTHENTIK_"
ENV_NAME = re.compile(r"^[A-Z][A-Z0-9_]+$")
# Compose keys that are deliberately fixed instead of passed through.
FIXED_IN_COMPOSE = {"DATABASE_URL"}


def _is_env_mapping(node: ast.expr) -> bool:
    if isinstance(node, ast.Attribute):
        if node.attr == "env":
            return True
        return node.attr == "environ" and isinstance(node.value, ast.Name) and node.value.id == "os"
    return isinstance(node, ast.Name) and node.id in ("env", "environ")


def _names_from_key(key: ast.expr) -> set[str]:
    if isinstance(key, ast.Constant) and isinstance(key.value, str):
        return {key.value}
    if (isinstance(key, ast.BinOp) and isinstance(key.op, ast.Add)
            and isinstance(key.left, ast.Name) and key.left.id == "prefix"
            and isinstance(key.right, ast.Constant) and isinstance(key.right.value, str)):
        return {OIDC_EXAMPLE_PREFIX + key.right.value}
    return set()


def _env_key(node: ast.AST) -> ast.expr | None:
    if isinstance(node, ast.Subscript) and _is_env_mapping(node.value):
        return node.slice
    if not (isinstance(node, ast.Call) and node.args):
        return None
    func = node.func
    if isinstance(func, ast.Attribute):
        if func.attr == "get" and _is_env_mapping(func.value):
            return node.args[0]
        if func.attr == "getenv" and isinstance(func.value, ast.Name) and func.value.id == "os":
            return node.args[0]
    name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
    if name in ("env_flag", "_env_flag") and len(node.args) == 2:
        return node.args[1]
    if name == "get_setting" and len(node.args) >= 2:
        key = node.args[1]
        if isinstance(key, ast.Constant) and isinstance(key.value, str):
            return ast.Constant(key.value.upper())
    return None


def env_names_read_by_app() -> set[str]:
    names: set[str] = set()
    for path in APP_DIR.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            key = _env_key(node)
            if key is not None:
                names |= _names_from_key(key)
    # Lowercase keys come from API payloads that happen to be named `env`.
    return {n for n in names if ENV_NAME.match(n)}


def compose_app_environment() -> dict[str, str]:
    """KEY -> raw value of `services.app.environment` (map form)."""
    env: dict[str, str] = {}
    in_app = in_env = False
    app_indent = env_indent = 0
    for line in COMPOSE_FILE.read_text(encoding="utf-8").splitlines():
        stripped = line.lstrip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(stripped)
        if in_env and indent <= env_indent:
            break
        if not in_app:
            if stripped == "app:" and indent > 0:
                in_app, app_indent = True, indent
            continue
        if indent <= app_indent:
            break
        if not in_env:
            if stripped == "environment:":
                in_env, env_indent = True, indent
            continue
        match = re.match(r"([A-Z][A-Z0-9_]*):\s*(.*)$", stripped)
        if match:
            env[match.group(1)] = match.group(2)
    return env


def test_scanner_finds_known_settings():
    # Guards against the scanner or the compose parser silently matching nothing,
    # e.g. after a refactor renames the helpers it recognises.
    found = env_names_read_by_app()
    settings_vars = {f.name.upper() for f in dataclasses.fields(Settings) if f.name != "env"}
    assert settings_vars <= found, f"scanner misses Settings fields: {sorted(settings_vars - found)}"
    assert {"OIDC_AUTHENTIK_SCOPE", "OIDC_AUTHENTIK_TRUST_EMAIL", "GITHUB_CLIENT_ID",
            "MICROSOFT_TENANT", "GITLAB_BASE_URL"} <= found
    assert len(found) >= 40  # 40 variables are read as of this test
    assert {"TOKEN_ENCRYPTION_KEY", "ADMIN_PASSWORD"} <= compose_app_environment().keys()


def test_compose_passes_every_setting_the_app_reads():
    missing = env_names_read_by_app() - compose_app_environment().keys()
    assert not missing, f"docker-compose.yaml environment is missing: {sorted(missing)}"


def test_compose_values_pass_through_the_same_variable():
    # A typo like `TOKEN_ENCRYPTION_KEY: ${TOKEN_ENCRYPTION_KY:-}` would make
    # Coolify offer the wrong variable while the key itself looks present.
    wrong = {
        key: value for key, value in compose_app_environment().items()
        if key not in FIXED_IN_COMPOSE and not re.match(rf"^\$\{{{key}(:?-[^}}]*)?\}}$", value)
    }
    assert not wrong, f"compose values not passed through from the same variable: {wrong}"
