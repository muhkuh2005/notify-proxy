"""Rate-limit window logic, bounded state + middleware 429 behavior."""
import pytest
from fastapi.testclient import TestClient
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from app import ratelimit
from app.config import get_settings
from app.ratelimit import RateLimitMiddleware, _allow, rate_key

# Every test here starts with an empty limiter (fixture in conftest.py).
pytestmark = pytest.mark.usefixtures("fresh_limiter")


async def _ok(request):
    return PlainTextResponse("ok")


def test_allow_sliding_window():
    for i in range(3):
        assert _allow("k", 3, 1000.0 + i * 0.1) is True
    assert _allow("k", 3, 1000.5) is False          # 4th within the 60s window
    assert _allow("k", 3, 1000.0 + 61) is True       # window slid → old hits expired
    # Only hits older than the window expire.
    assert _allow("k", 3, 1090.0) is True
    assert _allow("k", 3, 1100.0) is True
    assert _allow("k", 3, 1110.0) is False           # 1061, 1090, 1100 are within the window
    assert _allow("k", 3, 1122.0) is True            # 1061 expired, 1090 and 1100 not


def test_middleware_returns_429_over_limit():
    sub = Starlette(routes=[Route("/webhook/x", _ok, methods=["GET"]),
                            Route("/other", _ok, methods=["GET"])])
    sub.add_middleware(RateLimitMiddleware)
    client = TestClient(sub)

    for _ in range(get_settings().ratelimit_webhook_per_min):
        assert client.get("/webhook/x").status_code == 200
    assert client.get("/webhook/x").status_code == 429
    # unlimited path is never throttled
    assert client.get("/other").status_code == 200


def test_login_bucket_covers_login_and_oauth_paths(override_settings):
    override_settings(ratelimit_login_per_min=2)

    sub = Starlette(routes=[
        Route("/login", _ok), Route("/auth/github/login", _ok), Route("/webhook/x", _ok),
    ])
    sub.add_middleware(RateLimitMiddleware)
    # A trusted peer (private address, default TRUSTED_PROXIES): its
    # X-Forwarded-For names the client.
    client = TestClient(sub, client=("10.0.0.2", 50000), headers={"x-forwarded-for": "203.0.113.7"})

    assert client.get("/login").status_code == 200
    assert client.get("/auth/github/login").status_code == 200
    # /login and /auth/* share one bucket: the third hit is throttled...
    r = client.get("/auth/github/login")
    assert r.status_code == 429 and r.json() == {"detail": "rate limit exceeded"}
    assert client.get("/login").status_code == 429
    # ...while the webhook bucket is independent.
    assert client.get("/webhook/x").status_code == 200
    # Keys are bucket + client address.
    assert {"login:203.0.113.7", "webhook:203.0.113.7"} <= ratelimit._hits.keys()


def test_rate_key_groups_ipv6_by_64():
    assert rate_key("2001:db8:1:2:a::1") == rate_key("2001:db8:1:2:b::2") == "2001:db8:1:2::/64"
    assert rate_key("2001:db8:1:3::1") == "2001:db8:1:3::/64"
    assert rate_key("203.0.113.7") == "203.0.113.7"
    assert rate_key("testclient") == "testclient"
    assert rate_key("unknown") == "unknown"


def test_idle_keys_are_evicted_once_per_window():
    for key in ("a", "b", "c"):
        _allow(key, 10, 0.0)
    _allow("d", 10, 1.5)
    _allow("e", 10, 50.0)
    _allow("new", 10, 61.0)
    assert set(ratelimit._hits) == {"d", "e", "new"}
    _allow("new", 10, 62.0)
    # "d" has been idle since 61.5, but the next sweep is only due at 121.
    assert set(ratelimit._hits) == {"d", "e", "new"}
    _allow("new", 10, 121.0)
    assert set(ratelimit._hits) == {"new"}


def test_key_count_is_capped(monkeypatch):
    monkeypatch.setattr(ratelimit, "MAX_KEYS", 3)
    for key in ("k1", "k2", "k3", "k4"):
        assert _allow(key, 10, 5.0) is True
    assert len(ratelimit._hits) == 3
    assert "k1" not in ratelimit._hits
    # A known key is not a new one: no eviction.
    _allow("k4", 10, 5.0)
    assert set(ratelimit._hits) == {"k2", "k3", "k4"}


def test_v5_0_0_2_4_1_forged_header_cannot_reset_the_limit(override_settings):
    override_settings(ratelimit_webhook_per_min=2)
    sub = Starlette(routes=[Route("/webhook/x", _ok)])
    sub.add_middleware(RateLimitMiddleware)
    client = TestClient(sub, client=("198.51.100.20", 1))

    codes = [client.get("/webhook/x", headers={"x-forwarded-for": f"192.0.2.{i}"}).status_code for i in range(3)]
    assert codes == [200, 200, 429]
    assert set(ratelimit._hits) == {"webhook:198.51.100.20"}
