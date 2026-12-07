"""Security events on the logger `app.security` (RFC 0011, ASVS v5.0.0-16.3).

One line per event: `event=<name> client_ip=<r> [route=<r>] <key>=<r> ...`,
every value cut by `for_log` and written with `%r` (v5.0.0-16.4.1). Never a
token, password, header value other than the client address and user name, or
payload (v5.0.0-16.2.5).
"""
import logging
from typing import TYPE_CHECKING

from fastapi import HTTPException

from .client_address import client_ip

if TYPE_CHECKING:
    from .models import User

logger = logging.getLogger("app.security")


def for_log(value: str | None) -> str:
    return (value or "")[:200].replace("\r", "").replace("\n", "")


def log_event(level: int, event: str, request, **fields: object) -> None:
    """One line: event=<event> client_ip=<r> [route=<r>] <key>=<r> ...

    client_ip is app.client_address.client_ip(request). <r> is
    repr(for_log(str(value))). Fields whose value is None are left out. route
    is request.scope["route"].path when a route matched (FastAPI sets it before
    dependencies run), and is left out otherwise (middleware).
    """
    route = request.scope.get("route")
    values = {"client_ip": client_ip(request), "route": route.path if route else None, **fields}
    values = {key: value for key, value in values.items() if value is not None}
    logger.log(level, "event=%s" + "".join(f" {key}=%r" for key in values), event,
               *(for_log(str(value)) for value in values.values()))


class AccessDenied(HTTPException):
    """403 whose handler in app.main logs authz.denied first."""

    def __init__(self, detail: str, reason: str, user: "User") -> None:
        super().__init__(status_code=403, detail=detail)
        self.reason = reason
        self.user_id = user.id
        self.user = user.email or user.name or user.provider_sub
