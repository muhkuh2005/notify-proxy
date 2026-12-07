"""Failed HTTP Basic logins are limited per client (RFC 0012).

The app under test runs in Basic mode (conftest). The middleware is not
installed (RATELIMIT_ENABLED=false at import), but `_check_basic` reads the
switch per request, so `override_settings(ratelimit_enabled=True)` turns the
Basic limit on.
"""
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app import auth, ratelimit
from app.main import app

GOOD = ("admin", "test-password")
WRONG = ("admin", "wrong")
PROXY = ("10.0.1.5", 50000)  # a trusted peer under the default TRUSTED_PROXIES

pytestmark = pytest.mark.usefixtures("fresh_limiter")


@pytest.fixture
def clock(monkeypatch):
    """The monotonic clock `_check_basic` reads, set by the test."""
    now = SimpleNamespace(t=1000.0)
    monkeypatch.setattr(auth, "time", SimpleNamespace(monotonic=lambda: now.t))
    return now


@pytest.fixture
def limited(override_settings):
    override_settings(ratelimit_enabled=True, ratelimit_login_per_min=3)


def _client(ip: str) -> TestClient:
    return TestClient(app, client=PROXY, headers={"x-forwarded-for": ip})


def _basic_entries() -> int:
    return sum(len(dq) for key, dq in ratelimit._hits.items() if key.startswith("basic:"))


def test_v5_0_0_6_3_1_failed_basic_logins_are_limited(limited, clock):
    c = _client("203.0.113.7")
    for _ in range(3):
        r = c.get("/admin", auth=WRONG)
        assert r.status_code == 401 and "www-authenticate" in r.headers
    r = c.get("/admin", auth=WRONG)
    assert r.status_code == 429
    assert r.json() == {"detail": "rate limit exceeded"}
    assert "www-authenticate" not in r.headers
    # Decided before the credentials are compared: the right password does not help.
    assert c.get("/admin", auth=GOOD).status_code == 429
    # Limited attempts are not recorded on top.
    assert _basic_entries() == 3
    # The other Basic-guarded route is covered too.
    assert c.get("/pending", auth=GOOD).status_code == 429


def test_basic_limit_is_per_client_and_expires(limited, clock):
    c = _client("203.0.113.7")
    for _ in range(3):
        assert c.get("/admin", auth=WRONG).status_code == 401
    clock.t += 30
    assert c.get("/admin", auth=GOOD).status_code == 429
    assert _client("203.0.113.8").get("/admin", auth=GOOD).status_code == 200
    clock.t = 1000.0 + 60.5
    assert c.get("/admin", auth=GOOD).status_code == 200


def test_successful_basic_requests_are_never_throttled(limited, clock):
    c = _client("203.0.113.7")
    for _ in range(50):
        assert c.get("/admin", auth=GOOD).status_code == 200
    assert _basic_entries() == 0


def test_basic_limit_counts_only_wrong_credentials_and_obeys_the_switch(limited, override_settings, clock):
    c = _client("203.0.113.7")
    for _ in range(10):
        assert c.get("/admin").status_code == 401
    assert _basic_entries() == 0
    assert c.get("/admin", auth=GOOD).status_code == 200

    override_settings(ratelimit_enabled=False)
    for _ in range(20):
        assert c.get("/admin", auth=WRONG).status_code == 401
    assert _basic_entries() == 0
