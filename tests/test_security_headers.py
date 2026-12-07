"""Browser security headers on every response (ASVS v5.0.0-3.4)."""
import pytest
from fastapi.testclient import TestClient

from app.main import app

PATHS = ["/health", "/admin", "/static/style.css", "/webhook/unknown-token", "/does-not-exist"]


@pytest.mark.parametrize("path", PATHS)
def test_v5_0_0_3_4_every_response_carries_the_security_headers(path):
    r = TestClient(app).get(path, follow_redirects=False)

    assert r.headers["x-content-type-options"] == "nosniff"          # 3.4.4
    assert r.headers["referrer-policy"] == "no-referrer"             # 3.4.5
    assert r.headers["x-frame-options"] == "DENY"
    assert r.headers["cross-origin-opener-policy"] == "same-origin"  # 3.4.8
    csp = r.headers["content-security-policy"]                       # 3.4.3, 3.4.6
    for directive in ("default-src 'self'", "object-src 'none'", "base-uri 'none'", "frame-ancestors 'none'"):
        assert directive in csp


def test_v5_0_0_3_4_1_hsts_only_when_the_app_is_served_over_https(override_settings):
    assert "strict-transport-security" not in TestClient(app).get("/health").headers

    override_settings(base_url="https://notify.example")

    assert TestClient(app).get("/health").headers["strict-transport-security"] == "max-age=31536000"

