"""Logging setup in app.main: outgoing request URLs never reach the log."""
import asyncio
import logging

import httpx
import respx

import app.main  # noqa: F401  (importing it applies the logger setup under test)
from app.notifiers import telegram


def test_v5_0_0_16_2_5_outgoing_request_urls_are_not_logged_at_debug(caplog):
    # httpx logs every request URL at INFO; Telegram URLs embed the bot token.
    token = "999:fake-bot-token-must-not-be-logged"
    with caplog.at_level(logging.DEBUG), respx.mock:
        respx.post(f"https://api.telegram.org/bot{token}/sendMessage").mock(
            return_value=httpx.Response(200, json={"ok": True}))
        assert asyncio.run(telegram.send(token, "42", "hi")) is True

    assert token not in caplog.text
