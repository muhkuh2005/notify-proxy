"""Behaviour of the Coolify deploy step (.github/actions/coolify-deploy/deploy.sh).

The script runs with a PATH that holds only the tools it needs plus a fake
``curl``: trigger requests answer with ``FAKE_TRIGGER_RESPONSE``, status polls
answer with the lines of ``FAKE_STATUS_FILE`` one per call (the last line
repeats) and HTTP code ``FAKE_POLL_CODE``. Every test runs with and without
``jq``, because the deploy runner may lack it.
"""
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = (
    Path(__file__).resolve().parent.parent
    / ".github" / "actions" / "coolify-deploy" / "deploy.sh"
)
BASH = shutil.which("bash")
TOOLS = ("bash", "cat", "grep", "head", "mv", "sed", "sleep", "tail")

pytestmark = pytest.mark.skipif(
    any(shutil.which(tool) is None for tool in TOOLS),
    reason="deploy.sh needs bash and coreutils",
)

TOKEN = "test-bearer-token"
WEBHOOK = "https://coolify.example.test/api/v1/deploy?uuid=app-uuid"
TRIGGERED = '{"deployments":[{"message":"queued","deployment_uuid":"dep-1"}]}'

FAKE_CURL = r"""#!/usr/bin/env bash
printf '%s\n' "$*" >> "$FAKE_CURL_LOG"
for arg in "$@"; do
  case "$arg" in
    */api/v1/deployments/*)
      head -n 1 "$FAKE_STATUS_FILE"
      printf '%s' "${FAKE_POLL_CODE:-200}"
      if [ -n "$(tail -n +2 "$FAKE_STATUS_FILE")" ]; then
        tail -n +2 "$FAKE_STATUS_FILE" > "$FAKE_STATUS_FILE.next"
        mv "$FAKE_STATUS_FILE.next" "$FAKE_STATUS_FILE"
      fi
      exit 0
      ;;
  esac
done
printf '%s' "$FAKE_TRIGGER_RESPONSE"
exit "${FAKE_TRIGGER_EXIT:-0}"
"""


@pytest.fixture(params=["jq", "no-jq"])
def run_deploy(request, tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    tools = TOOLS + ("jq",) if request.param == "jq" else TOOLS
    for tool in tools:
        target = shutil.which(tool)
        if target is None:
            pytest.skip(f"{tool} is not installed")
        (bin_dir / tool).symlink_to(target)
    curl = bin_dir / "curl"
    curl.write_text(FAKE_CURL)
    curl.chmod(0o755)
    curl_log = tmp_path / "curl.log"
    status_file = tmp_path / "status"

    def run(statuses=('{"status":"finished"}',), **env_overrides):
        status_file.write_text("".join(f"{line}\n" for line in statuses))
        env = {
            "PATH": str(bin_dir),
            "WEBHOOK_URL": WEBHOOK,
            "COOLIFY_TOKEN": TOKEN,
            "LABEL": "notify-proxy",
            "POLL_INTERVAL_SECONDS": "0",
            "POLL_MAX_ATTEMPTS": "3",
            "FAKE_CURL_LOG": str(curl_log),
            "FAKE_STATUS_FILE": str(status_file),
            "FAKE_TRIGGER_RESPONSE": TRIGGERED,
            **env_overrides,
        }
        result = subprocess.run(
            [BASH, str(SCRIPT)], env=env, capture_output=True, text=True,
            timeout=30,
        )
        calls = curl_log.read_text().splitlines() if curl_log.exists() else []
        return result, calls

    return run


def test_missing_webhook_secret_fails_without_calling_coolify(run_deploy):
    result, calls = run_deploy(WEBHOOK_URL="")
    assert result.returncode != 0
    assert "::error::notify-proxy: webhook URL is empty" in result.stdout
    assert calls == []


def test_missing_token_fails_without_calling_coolify(run_deploy):
    result, calls = run_deploy(COOLIFY_TOKEN="")
    assert result.returncode != 0
    assert "::error::notify-proxy: Coolify API token is empty" in result.stdout
    assert calls == []


@pytest.mark.parametrize("url", ["not a url", "https:///no-host"])
def test_unparsable_webhook_url_fails(run_deploy, url):
    result, calls = run_deploy(WEBHOOK_URL=url)
    assert result.returncode != 0
    assert "::error::notify-proxy: could not parse" in result.stdout
    assert calls == []


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("POLL_INTERVAL_SECONDS", "abc"),
        ("POLL_INTERVAL_SECONDS", "0.5"),
        ("POLL_INTERVAL_SECONDS", "08"),
        ("POLL_MAX_ATTEMPTS", "0"),
        ("POLL_MAX_ATTEMPTS", "99999999999999999999"),
    ],
)
def test_invalid_poll_settings_fail(run_deploy, name, value):
    result, calls = run_deploy(**{name: value})
    assert result.returncode != 0
    assert "::error::" in result.stdout
    assert calls == []


def test_finished_deployment_succeeds(run_deploy):
    result, calls = run_deploy(statuses=['{"status":"queued"}', '{"status":"finished"}'])
    assert result.returncode == 0, result.stdout + result.stderr
    assert "deployment finished (uuid=dep-1)" in result.stdout
    assert " --post301 --post302 -X POST " + WEBHOOK + " " in calls[0]
    assert "https://coolify.example.test/api/v1/deployments/dep-1" in calls[1]
    assert len(calls) == 3


@pytest.mark.parametrize("secret", [f' "{WEBHOOK}" ', f"'{WEBHOOK}'", f"{WEBHOOK}\r\n"])
def test_quoted_or_padded_webhook_secret_is_cleaned(run_deploy, secret):
    result, calls = run_deploy(WEBHOOK_URL=secret)
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"-X POST {WEBHOOK} " in calls[0]


@pytest.mark.parametrize(
    "status",
    ["failed", "failed-with-errors", "error", "cancelled", "cancelled-by-user"],
)
def test_failed_or_cancelled_deployment_fails(run_deploy, status):
    result, _ = run_deploy(statuses=[f'{{"status":"{status}"}}'])
    assert result.returncode != 0
    assert "::error::notify-proxy: deployment" in result.stdout
    assert f"status={status}" in result.stdout


def test_polling_timeout_fails(run_deploy):
    result, calls = run_deploy(statuses=['{"status":"in_progress"}'])
    assert result.returncode != 0
    assert "::error::notify-proxy: polling timed out" in result.stdout
    assert len(calls) == 1 + 3  # trigger + POLL_MAX_ATTEMPTS polls


def test_rejected_status_request_fails_at_once(run_deploy):
    result, calls = run_deploy(
        statuses=['{"message":"Unauthenticated."}'], FAKE_POLL_CODE="401",
    )
    assert result.returncode != 0
    assert "::error::notify-proxy: status request rejected with HTTP 401" in result.stdout
    assert "Unauthenticated." in result.stdout
    assert len(calls) == 2


def test_not_found_status_is_retried(run_deploy):
    result, calls = run_deploy(
        statuses=['{"message":"Not found."}'], FAKE_POLL_CODE="404",
    )
    assert result.returncode != 0
    assert "polling timed out" in result.stdout
    assert len(calls) == 1 + 3


def test_trigger_response_without_uuid_fails(run_deploy):
    result, calls = run_deploy(FAKE_TRIGGER_RESPONSE='{"message":"Unauthenticated."}')
    assert result.returncode != 0
    assert "::error::notify-proxy: no deployment_uuid" in result.stdout
    assert "Unauthenticated." in result.stdout
    assert len(calls) == 1


def test_failed_trigger_request_fails(run_deploy):
    result, calls = run_deploy(FAKE_TRIGGER_RESPONSE="", FAKE_TRIGGER_EXIT="7")
    assert result.returncode != 0
    assert "::error::notify-proxy: trigger request failed" in result.stdout
    assert len(calls) == 1


def test_server_text_cannot_inject_workflow_commands(run_deploy):
    result, _ = run_deploy(FAKE_TRIGGER_RESPONSE="<html>\n::warning::injected\n</html>")
    assert result.returncode != 0
    assert not any(
        line.startswith("::warning::") for line in result.stdout.splitlines()
    )


def test_logs_neither_token_nor_webhook_path(run_deploy):
    result, _ = run_deploy()
    assert result.returncode == 0, result.stdout + result.stderr
    output = result.stdout + result.stderr
    assert TOKEN not in output
    assert "app-uuid" not in output
    assert "triggering deployment on coolify.example.test" in output
