"""Browser security headers on every response (ASVS v5.0.0-3.4)."""
from starlette.datastructures import MutableHeaders

from .config import get_settings

# ponytail: 'unsafe-inline' because the templates carry inline scripts, event
# handlers and styles; drop it once they have moved to /static.
CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
       "img-src 'self' data:; object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
HEADERS = {
    "Content-Security-Policy": CSP,          # 3.4.3, 3.4.6: no embedding in other sites
    "X-Frame-Options": "DENY",               # the same for browsers without frame-ancestors
    "X-Content-Type-Options": "nosniff",     # 3.4.4
    "Referrer-Policy": "no-referrer",        # 3.4.5: webhook URLs carry the project token
    "Cross-Origin-Opener-Policy": "same-origin",  # 3.4.8
}
HSTS = "max-age=31536000"  # 3.4.1; without includeSubDomains: the host's siblings are not ours


class SecurityHeadersMiddleware:
    """Pure ASGI, so background tasks and streaming responses are untouched."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in HEADERS.items():
                    headers.setdefault(name, value)
                if get_settings().base_url.startswith("https"):
                    headers.setdefault("Strict-Transport-Security", HSTS)
            await send(message)

        await self.app(scope, receive, send_with_headers)
