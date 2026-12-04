"""Security properties of app/routes/webhook.py.

- v5.0.0-16.2.5: webhook payloads are third-party data (URLs may carry
  tokens), so the DEBUG line in _format_message records only the payload's
  keys, never its values.
- v5.0.0-11.2.4: the central Coolify token is compared in constant time.
"""
import logging
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.routes import webhook
from app.routes.webhook import _format_message

client = TestClient(app)

TOKEN = "sec-test-incoming-token"
_SECRET_URL = "https://user:s3cr3t-pass@example.com/hook?token=leak-me-123"


@pytest.fixture(autouse=True)
def incoming_token(monkeypatch):
    """Pin the central token so a token exported in the shell cannot interfere."""
    monkeypatch.setattr(webhook, "COOLIFY_INCOMING_TOKEN", TOKEN)


@pytest.mark.parametrize(("payload", "keys"), [
    ({"application_name": "web-app", "deployment_url": _SECRET_URL, "message": "leak-me-123"},
     "['application_name', 'deployment_url', 'message']"),
    ({"server_name": "srv-host", "url": _SECRET_URL, "message": "leak-me-123"},
     "['server_name', 'url', 'message']"),
])
def test_v5_0_0_16_2_5_debug_log_holds_payload_keys_but_no_values(caplog, payload, keys):
    with caplog.at_level(logging.DEBUG, logger="app.routes.webhook"):
        _format_message(payload)

    messages = [r.getMessage() for r in caplog.records]
    assert messages == [f"payload keys: {keys}"]
    logged = "\n".join(messages)
    for value in payload.values():
        assert value not in logged
    assert "s3cr3t-pass" not in logged


@pytest.mark.parametrize("token", [
    "wrong-token",
    f"{TOKEN}-but-longer",
    "sec",
    "sëc-test-incoming-token",  # non-ASCII: str compare_digest would raise TypeError
])
def test_coolify_webhook_rejects_wrong_token_with_404(token):
    resp = client.post(f"/webhook/coolify/{token}", json={"status": "finished"})
    assert resp.status_code == 404
    assert resp.json() == {"detail": "unknown token"}


@pytest.mark.parametrize("configured", [None, ""])
def test_coolify_webhook_without_configured_token_is_404(monkeypatch, configured):
    monkeypatch.setattr(webhook, "COOLIFY_INCOMING_TOKEN", configured)
    resp = client.post(f"/webhook/coolify/{TOKEN}", json={"status": "finished"})
    assert resp.status_code == 404


def test_coolify_webhook_with_undecodable_configured_token_is_404_not_500(monkeypatch):
    # os.environ maps a non-UTF-8 byte to a lone surrogate; encoding must not crash.
    monkeypatch.setattr(webhook, "COOLIFY_INCOMING_TOKEN", "abc\udcff")
    resp = client.post("/webhook/coolify/abc", json={"status": "finished"})
    assert resp.status_code == 404


def test_coolify_webhook_accepts_correct_token():
    resp = client.post(f"/webhook/coolify/{TOKEN}", json={})
    assert resp.status_code == 200
    assert resp.json() == {"routed": False, "reason": "empty ping"}


def test_v5_0_0_11_2_4_coolify_token_is_compared_in_constant_time(monkeypatch):
    calls = []

    def spy(a, b):
        calls.append((a, b))
        return False

    # Scoped to the webhook module so other compare_digest users are unaffected.
    monkeypatch.setattr(webhook, "secrets", SimpleNamespace(compare_digest=spy))
    resp = client.post("/webhook/coolify/wrong-token", json={})

    assert resp.status_code == 404
    assert calls == [(b"wrong-token", TOKEN.encode())]
