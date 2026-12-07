"""Simple in-memory sliding-window rate limiting.

Per-process and per client address — adequate for a single-instance
deployment. Applied to login/OAuth and webhook paths to blunt brute-force and
spam, and to failed HTTP Basic logins (`basic_login_limited`, used by
`auth._check_basic`). Keys are `<bucket>:<rate_key(client_ip)>`; idle keys are
swept once per window and the key count is capped, so the state stays bounded.
Disable or tune via env (RATELIMIT_ENABLED, RATELIMIT_LOGIN_PER_MIN,
RATELIMIT_WEBHOOK_PER_MIN); TRUSTED_PROXIES decides the client address.
"""
import ipaddress
import threading
import time
from collections import deque

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse

from .client_address import client_ip
from .config import get_settings

WINDOW = 60.0
MAX_KEYS = 10_000                    # ponytail: fixed cap, a setting if anyone hits it
_hits: dict[str, deque] = {}
_lock = threading.Lock()             # _check_basic runs in FastAPI's threadpool
_next_sweep = 0.0


def enabled() -> bool:
    return get_settings().ratelimit_enabled


def rate_key(ip: str) -> str:
    """ip for IPv4 (and non-IP strings); the /64 network for IPv6."""
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return ip
    if isinstance(address, ipaddress.IPv6Address):
        return str(ipaddress.IPv6Network((address, 64), strict=False))
    return ip


def _sweep(now: float) -> None:
    """Under _lock, at most once per WINDOW: delete keys whose deque is empty
    or whose newest entry is older than now - WINDOW."""
    global _next_sweep
    if now < _next_sweep:
        return
    _next_sweep = now + WINDOW
    cutoff = now - WINDOW
    for key in [k for k, dq in _hits.items() if not dq or dq[-1] < cutoff]:
        del _hits[key]


def _hits_for(key: str, now: float, create: bool) -> deque | None:
    """Under _lock: sweep if due, prune entries older than WINDOW, return the
    deque (created when create=True; when _hits is at MAX_KEYS the oldest
    inserted key is dropped first)."""
    _sweep(now)
    dq = _hits.get(key)
    if dq is None:
        if not create:
            return None
        if len(_hits) >= MAX_KEYS:
            del _hits[next(iter(_hits))]
        dq = _hits[key] = deque()
    cutoff = now - WINDOW
    while dq and dq[0] < cutoff:
        dq.popleft()
    return dq


def _allow(key: str, limit: int, now: float) -> bool:
    with _lock:
        dq = _hits_for(key, now, create=True)
        if len(dq) >= limit:
            return False
        dq.append(now)
        return True


def _basic_key(ip: str) -> str:
    return f"basic:{rate_key(ip)}"


def basic_login_limited(ip: str, now: float) -> bool:
    """True when key "basic:<rate_key(ip)>" has >= ratelimit_login_per_min
    failures in the last WINDOW. Does not create a key."""
    limit = get_settings().ratelimit_login_per_min
    with _lock:
        dq = _hits_for(_basic_key(ip), now, create=False)
        return dq is not None and len(dq) >= limit


def record_basic_failure(ip: str, now: float) -> None:
    """Append now to "basic:<rate_key(ip)>"."""
    with _lock:
        _hits_for(_basic_key(ip), now, create=True).append(now)


class RateLimitMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        path = request.url.path
        if path == "/login" or path.startswith("/auth/"):
            bucket, limit = "login", get_settings().ratelimit_login_per_min
        elif path.startswith("/webhook/"):
            bucket, limit = "webhook", get_settings().ratelimit_webhook_per_min
        else:
            return await call_next(request)

        if not _allow(f"{bucket}:{rate_key(client_ip(request))}", limit, time.monotonic()):
            return JSONResponse({"detail": "rate limit exceeded"}, status_code=429)
        return await call_next(request)
