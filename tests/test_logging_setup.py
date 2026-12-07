"""Logging setup in app.main: outgoing request URLs never reach the log."""
import asyncio
import logging

import httpx
import respx

import app.main  # noqa: F401  (importing it applies the logger setup under test)
from app.notifiers import telegram
from tests.test_startup import _run_child


def test_v5_0_0_16_2_5_outgoing_request_urls_are_not_logged_at_debug(caplog):
    # httpx logs every request URL at INFO; Telegram URLs embed the bot token.
    token = "999:fake-bot-token-must-not-be-logged"
    with caplog.at_level(logging.DEBUG), respx.mock:
        respx.post(f"https://api.telegram.org/bot{token}/sendMessage").mock(
            return_value=httpx.Response(200, json={"ok": True}))
        assert asyncio.run(telegram.send(token, "42", "hi")) is True

    assert token not in caplog.text


def test_v5_0_0_16_2_5_pkce_code_verifier_is_not_logged_at_debug(tmp_path):
    # authlib logs "Using code_verifier: '<value>'" at DEBUG during the OIDC login
    # redirect. Logger levels are process-global, so this runs in a child that boots
    # with LOG_LEVEL=DEBUG and OIDC enabled, and reads the child's own log output.
    script = """
        import httpx
        import respx
        from fastapi.testclient import TestClient

        iss = "http://idp.test/realm"
        with respx.mock(assert_all_called=False) as mock:
            mock.get(iss + "/.well-known/openid-configuration").mock(return_value=httpx.Response(200, json={
                "issuer": iss, "authorization_endpoint": iss + "/auth",
                "token_endpoint": iss + "/token", "jwks_uri": iss + "/jwks"}))
            from app.main import app
            c = TestClient(app, base_url="https://testserver")
            r = c.get("/auth/kc/login", follow_redirects=False)
        assert r.status_code == 302 and "code_challenge=" in r.headers["location"], r.headers
        print("LOGIN_OK")
    """
    result = _run_child(
        tmp_path, script,
        LOG_LEVEL="DEBUG", OAUTH_ENABLED_PROVIDERS="kc", SESSION_SECRET="s" * 48,
        BASE_URL="https://notify.example.test", ADMIN_PASSWORD="",
        OIDC_KC_DISCOVERY_URL="http://idp.test/realm/.well-known/openid-configuration",
        OIDC_KC_CLIENT_ID="fake-client-id", OIDC_KC_CLIENT_SECRET="fake-client-secret",
    )
    assert "LOGIN_OK" in result.stdout, result.stderr
    assert "DEBUG" in result.stderr  # the child really logs at DEBUG
    assert "code_verifier" not in result.stderr
