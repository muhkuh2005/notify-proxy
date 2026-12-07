"""Logging setup in app.main: the uvicorn access-log filter drops /health
probe lines only, and outgoing request URLs never reach the log."""
import asyncio
import logging

import httpx
import respx

from app.main import _SuppressHealthAccessLog
from app.notifiers import telegram


def _rec(path: str, status: int = 200) -> logging.LogRecord:
    return logging.LogRecord(
        "uvicorn.access", logging.INFO, "", 0,
        '%s - "%s %s HTTP/%s" %d', ("127.0.0.1", "GET", path, "1.1", status), None,
    )


def test_health_lines_dropped():
    assert _SuppressHealthAccessLog().filter(_rec("/health")) is False


def test_failed_health_lines_kept():
    # An unhealthy answer is worth a line even when LOG_LEVEL hides warnings.
    assert _SuppressHealthAccessLog().filter(_rec("/health", 503)) is True


def test_other_lines_kept():
    f = _SuppressHealthAccessLog()
    assert f.filter(_rec("/webhook/coolify/x")) is True
    assert f.filter(_rec("/admin")) is True


def test_non_access_record_kept():
    # records without the expected args tuple pass through untouched
    rec = logging.LogRecord("app", logging.INFO, "", 0, "plain message", None, None)
    assert _SuppressHealthAccessLog().filter(rec) is True


def test_v5_0_0_16_2_5_outgoing_request_urls_are_not_logged_at_debug(caplog):
    # httpx logs every request URL at INFO; Telegram URLs embed the bot token.
    # app.main is imported above, so its logger setup is in effect.
    token = "999:fake-bot-token-must-not-be-logged"
    with caplog.at_level(logging.DEBUG), respx.mock:
        respx.post(f"https://api.telegram.org/bot{token}/sendMessage").mock(
            return_value=httpx.Response(200, json={"ok": True}))
        assert asyncio.run(telegram.send(token, "42", "hi")) is True

    assert token not in caplog.text
