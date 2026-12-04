"""docker-compose.yaml must pass through every setting the app reads.

Coolify only offers (and sets) the variables a compose file references, so a
setting missing from the `environment:` block silently never reaches the
container. This test collects the fixed variable names read in `app/` and
checks them against the compose keys, so the two cannot drift apart again.
"""
import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
APP_DIR = ROOT / "app"
COMPOSE_FILE = ROOT / "docker-compose.yaml"

# Generic OIDC providers are configured via OIDC_<NAME>_<SUFFIX>; the compose
# file ships the "authentik" example, so every suffix must exist for it.
OIDC_EXAMPLE_PREFIX = "OIDC_AUTHENTIK_"
ENV_NAME = re.compile(r"^[A-Z][A-Z0-9_]+$")


def _is_env_mapping(node: ast.expr) -> bool:
    """`os.environ` or a parameter named `env` (an injected os.environ)."""
    if isinstance(node, ast.Attribute):
        return node.attr == "environ" and isinstance(node.value, ast.Name) and node.value.id == "os"
    return isinstance(node, ast.Name) and node.id == "env"


def _names_from_key(key: ast.expr) -> set[str]:
    if isinstance(key, ast.Constant) and isinstance(key.value, str):
        return {key.value}
    # prefix + "SUFFIX" -> the generic OIDC provider settings
    if (isinstance(key, ast.BinOp) and isinstance(key.op, ast.Add)
            and isinstance(key.right, ast.Constant) and isinstance(key.right.value, str)):
        return {OIDC_EXAMPLE_PREFIX + key.right.value}
    return set()


def env_names_read_by_app() -> set[str]:
    names: set[str] = set()
    for path in APP_DIR.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(), filename=str(path))):
            key = None
            if isinstance(node, ast.Call) and node.args:
                func = node.func
                if isinstance(func, ast.Attribute) and func.attr == "get" and _is_env_mapping(func.value):
                    key = node.args[0]
                elif isinstance(func, ast.Name) and func.id == "_env_flag" and len(node.args) == 2:
                    key = node.args[1]
            elif isinstance(node, ast.Subscript) and _is_env_mapping(node.value):
                key = node.slice
            if key is not None:
                names |= _names_from_key(key)
    # Lowercase keys come from API payloads that happen to be named `env`.
    return {n for n in names if ENV_NAME.match(n)}


def compose_environment_keys() -> set[str]:
    keys: set[str] = set()
    block_indent = None
    for line in COMPOSE_FILE.read_text().splitlines():
        stripped = line.lstrip()
        indent = len(line) - len(stripped)
        if block_indent is None:
            if stripped == "environment:":
                block_indent = indent
            continue
        if not stripped or stripped.startswith("#"):
            continue
        if indent <= block_indent:
            break
        match = re.match(r"([A-Z][A-Z0-9_]*):", stripped)
        if match:
            keys.add(match.group(1))
    return keys


def test_scanner_finds_known_settings():
    # Guards against the scanner silently matching nothing.
    found = env_names_read_by_app()
    assert {"TOKEN_ENCRYPTION_KEY", "DATABASE_URL", "PROXY_AUTH_ENABLED",
            "OIDC_AUTHENTIK_SCOPE", "GITHUB_CLIENT_ID"} <= found
    assert "id" not in found


def test_compose_passes_every_setting_the_app_reads():
    missing = env_names_read_by_app() - compose_environment_keys()
    assert not missing, f"docker-compose.yaml environment is missing: {sorted(missing)}"
