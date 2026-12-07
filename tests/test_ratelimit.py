"""Rate-limit window logic + middleware 429 behavior."""
import uuid
from types import SimpleNamespace

from fastapi.testclient import TestClient
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from app.config import get_settings
from app.ratelimit import RateLimitMiddleware, _allow, _client_ip, _hits


def test_allow_sliding_window():
    _hits.clear()
    for i in range(3):
        assert _allow("k", 3, 1000.0 + i * 0.1) is True
    assert _allow("k", 3, 1000.5) is False          # 4th within the 60s window
    assert _allow("k", 3, 1000.0 + 61) is True       # window slid → old hits expired


def test_client_ip_prefers_forwarded_for():
    req = SimpleNamespace(headers={"x-forwarded-for": "1.2.3.4, 5.6.7.8"},
                          client=SimpleNamespace(host="9.9.9.9"))
    assert _client_ip(req) == "1.2.3.4"
    req2 = SimpleNamespace(headers={}, client=SimpleNamespace(host="9.9.9.9"))
    assert _client_ip(req2) == "9.9.9.9"


def test_middleware_returns_429_over_limit():
    _hits.clear()

    async def ep(request):
        return PlainTextResponse("ok")

    sub = Starlette(routes=[Route("/webhook/x", ep, methods=["GET"]),
                            Route("/other", ep, methods=["GET"])])
    sub.add_middleware(RateLimitMiddleware)
    client = TestClient(sub)

    for _ in range(get_settings().ratelimit_webhook_per_min):
        assert client.get("/webhook/x").status_code == 200
    assert client.get("/webhook/x").status_code == 429
    # unlimited path is never throttled
    assert client.get("/other").status_code == 200


def test_login_bucket_covers_login_and_oauth_paths(override_settings):
    override_settings(ratelimit_login_per_min=2)

    async def ep(request):
        return PlainTextResponse("ok")

    sub = Starlette(routes=[
        Route("/login", ep), Route("/auth/github/login", ep), Route("/webhook/x", ep),
    ])
    sub.add_middleware(RateLimitMiddleware)
    # A client address of its own (fresh per run): buckets filled by other
    # tests or an earlier run never interfere.
    client = TestClient(sub, headers={"x-forwarded-for": f"client-{uuid.uuid4().hex}"})

    assert client.get("/login").status_code == 200
    assert client.get("/auth/github/login").status_code == 200
    # /login and /auth/* share one bucket: the third hit is throttled...
    r = client.get("/auth/github/login")
    assert r.status_code == 429 and r.json() == {"detail": "rate limit exceeded"}
    assert client.get("/login").status_code == 429
    # ...while the webhook bucket is independent.
    assert client.get("/webhook/x").status_code == 200
