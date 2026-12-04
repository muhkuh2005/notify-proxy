"""Security properties of app/routes/webhook.py.

- v5.0.0-16.2.5: webhook payloads are third-party data (URLs may carry
  tokens), so DEBUG logging records only the payload's keys, never values.
- v5.0.0-11.2.4: the central Coolify token is compared in constant time.
"""
import logging

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.routes import webhook
from app.routes.webhook import _format_message

client = TestClient(app)

_SECRET_URL = "https://user:s3cr3t-pass@example.com/hook?token=leak-me-123"


@pytest.mark.parametrize("payload", [
    {"application_name": "web", "deployment_url": _SECRET_URL, "message": "leak-me-123"},
    {"server_name": "srv", "url": _SECRET_URL, "message": "leak-me-123"},
])
def test_v5_0_0_16_2_5_debug_log_holds_payload_keys_but_no_values(caplog, payload):
    with caplog.at_level(logging.DEBUG, logger="app.routes.webhook"):
        _format_message(payload)

    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "deployment_url" in logged or "url" in logged
    assert "leak-me-123" not in logged
    assert "s3cr3t-pass" not in logged
    assert "srv" not in logged and "'web'" not in logged


@pytest.mark.parametrize("token", [
    "wrong-token",
    "test-incoming-token-but-longer",
    "test",
    "tést-incoming-token",  # non-ASCII: str compare_digest would raise TypeError
])
def test_coolify_webhook_rejects_wrong_token_with_404(token):
    resp = client.post(f"/webhook/coolify/{token}", json={"status": "finished"})
    assert resp.status_code == 404
    assert resp.json() == {"detail": "unknown token"}


@pytest.mark.parametrize("configured", [None, ""])
def test_coolify_webhook_without_configured_token_is_404(monkeypatch, configured):
    monkeypatch.setattr(webhook, "COOLIFY_INCOMING_TOKEN", configured)
    resp = client.post("/webhook/coolify/test-incoming-token", json={"status": "finished"})
    assert resp.status_code == 404


def test_coolify_webhook_accepts_correct_token():
    resp = client.post("/webhook/coolify/test-incoming-token", json={})
    assert resp.status_code == 200
    assert resp.json() == {"routed": False, "reason": "empty ping"}


def test_v5_0_0_11_2_4_coolify_token_is_compared_in_constant_time(monkeypatch):
    calls = []
    real = webhook.secrets.compare_digest

    def spy(a, b):
        calls.append((a, b))
        return real(a, b)

    monkeypatch.setattr(webhook.secrets, "compare_digest", spy)
    resp = client.post("/webhook/coolify/wrong-token", json={})

    assert resp.status_code == 404
    assert calls == [(b"wrong-token", b"test-incoming-token")]
