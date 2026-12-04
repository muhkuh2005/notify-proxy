"""Notifier transports: success, error and fallback paths.

HTTP is mocked at the transport with respx, SMTP by replacing ``smtplib.SMTP``.
"""
import asyncio
import json
import logging
import uuid

import httpx
import pytest
import respx

from app.notifiers import discord, mattermost, ntfy, slack, telegram
from app.notifiers import email as email_notifier

TG_HOST = "api.telegram.org"
BOT = "123:abc"
MM = "https://mm.test"


def _run(coro):
    return asyncio.run(coro)


def _tg_path(method: str) -> str:
    return f"/bot{BOT}/{method}"


def _update(username, chat_id, key="message"):
    return {"update_id": 1, key: {"chat": {"id": chat_id, "username": username}}}


# ── ntfy ────────────────────────────────────────────────────────────────────
def test_ntfy_success_with_unicode_title():
    # Regression: emoji/em-dash titles must work (they're sent in the JSON body,
    # not an HTTP header which can't carry non-ASCII).
    with respx.mock:
        route = respx.post("https://ntfy.sh").mock(return_value=httpx.Response(200))
        assert _run(ntfy.send("https://ntfy.sh", "alerts", "✅ app — finished", "body")) is True
        import json
        sent = json.loads(route.calls.last.request.content)
        assert sent["topic"] == "alerts" and sent["title"] == "✅ app — finished"


def test_ntfy_includes_priority_tags_click_markdown():
    import json
    with respx.mock:
        route = respx.post("https://ntfy.sh").mock(return_value=httpx.Response(200))
        _run(ntfy.send("https://ntfy.sh", "t", "Ti", "body",
                       priority=4, tags=["rotating_light"], click="https://x", markdown=True))
        sent = json.loads(route.calls.last.request.content)
        assert sent["priority"] == 4
        assert sent["tags"] == ["rotating_light"]
        assert sent["click"] == "https://x"
        assert sent["markdown"] is True


def test_ntfy_failure():
    with respx.mock:
        respx.post("https://ntfy.sh").mock(return_value=httpx.Response(403, text="forbidden"))
        assert _run(ntfy.send("https://ntfy.sh", "alerts", "T", "body")) is False


def test_ntfy_sends_auth_header_with_token():
    with respx.mock:
        route = respx.post("https://ntfy.sh").mock(return_value=httpx.Response(200))
        _run(ntfy.send("https://ntfy.sh", "alerts", "T", "body", token="secret"))
        assert route.calls.last.request.headers["Authorization"] == "Bearer secret"


# ── Slack / Discord ─────────────────────────────────────────────────────────
def test_slack_success_and_failure():
    with respx.mock:
        respx.post("https://hooks.slack.com/x").mock(return_value=httpx.Response(200, text="ok"))
        assert _run(slack.send("https://hooks.slack.com/x", "hi")) is True
    with respx.mock:
        respx.post("https://hooks.slack.com/x").mock(return_value=httpx.Response(500))
        assert _run(slack.send("https://hooks.slack.com/x", "hi")) is False


def test_discord_success_and_failure():
    with respx.mock:
        respx.post("https://discord.com/api/webhooks/x").mock(return_value=httpx.Response(204))
        assert _run(discord.send("https://discord.com/api/webhooks/x", "hi")) is True
    with respx.mock:
        respx.post("https://discord.com/api/webhooks/x").mock(return_value=httpx.Response(400))
        assert _run(discord.send("https://discord.com/api/webhooks/x", "hi")) is False


def test_discord_truncates_long_content():
    with respx.mock:
        route = respx.post("https://discord.com/api/webhooks/x").mock(return_value=httpx.Response(204))
        _run(discord.send("https://discord.com/api/webhooks/x", "A" * 5000))
        assert len(route.calls.last.request.read()) < 4000  # body trimmed to ~2000 chars


def test_discord_disables_mentions():
    # Payload text must never ping @everyone, users or roles.
    with respx.mock:
        route = respx.post("https://discord.com/api/webhooks/x").mock(return_value=httpx.Response(204))
        _run(discord.send("https://discord.com/api/webhooks/x", "@everyone <@&123>"))
        sent = json.loads(route.calls.last.request.read())
        assert sent["allowed_mentions"] == {"parse": []}
        assert sent["content"] == "@everyone <@&123>"


# ── Slack / Discord / ntfy: transport exceptions ────────────────────────────
@pytest.mark.parametrize(
    "call, url, logger_name, expected_msg",
    [
        (lambda: slack.send("https://hooks.slack.com/x", "hi"),
         "https://hooks.slack.com/x", "app.notifiers.slack", "slack send failed"),
        (lambda: discord.send("https://discord.com/api/webhooks/x", "hi"),
         "https://discord.com/api/webhooks/x", "app.notifiers.discord", "discord send failed"),
        (lambda: ntfy.send("https://ntfy.sh", "alerts", "T", "body"),
         "https://ntfy.sh", "app.notifiers.ntfy", "ntfy send failed"),
    ],
    ids=["slack", "discord", "ntfy"],
)
def test_webhook_notifiers_return_false_and_log_on_transport_error(
    caplog, call, url, logger_name, expected_msg
):
    with respx.mock:
        route = respx.post(url).mock(side_effect=httpx.ConnectError("connection refused"))
        with caplog.at_level(logging.ERROR, logger=logger_name):
            assert _run(call()) is False
        assert route.called
    assert any(expected_msg in r.getMessage() and r.exc_info for r in caplog.records)


def test_discord_sends_placeholder_for_empty_content():
    with respx.mock:
        route = respx.post("https://discord.com/api/webhooks/x").mock(return_value=httpx.Response(204))
        assert _run(discord.send("https://discord.com/api/webhooks/x", "")) is True
    assert json.loads(route.calls.last.request.content) == {
        "content": "(no content)", "allowed_mentions": {"parse": []},
    }


def test_ntfy_minimal_payload_has_no_optional_keys_or_auth():
    with respx.mock:
        route = respx.post("https://ntfy.sh").mock(return_value=httpx.Response(200))
        assert _run(ntfy.send("https://ntfy.sh/", "alerts", "T", "body")) is True
    req = route.calls.last.request
    assert json.loads(req.content) == {"topic": "alerts", "title": "T", "message": "body"}
    assert "Authorization" not in req.headers


# ── Telegram ────────────────────────────────────────────────────────────────
def test_telegram_send():
    with respx.mock:
        respx.route(host="api.telegram.org", method="POST").mock(return_value=httpx.Response(200, json={"ok": True}))
        assert _run(telegram.send("123:abc", "42", "hello")) is True
    with respx.mock:
        respx.route(host="api.telegram.org", method="POST").mock(return_value=httpx.Response(400, json={"ok": False}))
        assert _run(telegram.send("123:abc", "42", "hello")) is False


def test_telegram_resolve_chat_id():
    with respx.mock:
        respx.route(host="api.telegram.org", method="GET").mock(
            return_value=httpx.Response(200, json={"ok": True, "result": {"id": -100123}})
        )
        assert _run(telegram.resolve_chat_id("123:abc", "@chan")) == "-100123"


# ── Telegram: send_detail ───────────────────────────────────────────────────
def test_telegram_send_detail_success_payload():
    with respx.mock:
        route = respx.post(host=TG_HOST, path=_tg_path("sendMessage")).mock(
            return_value=httpx.Response(200, json={"ok": True}))
        assert _run(telegram.send_detail(BOT, "42", "<b>hi</b>")) == (True, None)
    assert json.loads(route.calls.last.request.content) == {
        "chat_id": "42",
        "text": "<b>hi</b>",
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }


def test_telegram_send_detail_returns_telegram_description(caplog):
    with respx.mock:
        respx.post(host=TG_HOST, path=_tg_path("sendMessage")).mock(
            return_value=httpx.Response(
                403, json={"ok": False, "description": "Forbidden: bot was blocked by the user"}))
        with caplog.at_level(logging.ERROR, logger="app.notifiers.telegram"):
            ok, err = _run(telegram.send_detail(BOT, "42", "hi"))
    assert ok is False
    assert err == "403 Forbidden: bot was blocked by the user"
    assert any("Telegram error 403" in r.getMessage() for r in caplog.records)


def test_telegram_send_detail_falls_back_to_raw_text_for_non_json_error():
    with respx.mock:
        respx.post(host=TG_HOST, path=_tg_path("sendMessage")).mock(
            return_value=httpx.Response(502, text="Bad Gateway"))
        assert _run(telegram.send_detail(BOT, "42", "hi")) == (False, "502 Bad Gateway")


def test_telegram_send_detail_returns_exception_text_on_transport_error(caplog):
    with respx.mock:
        respx.post(host=TG_HOST, path=_tg_path("sendMessage")).mock(
            side_effect=httpx.ConnectTimeout("timed out"))
        with caplog.at_level(logging.ERROR, logger="app.notifiers.telegram"):
            assert _run(telegram.send_detail(BOT, "42", "hi")) == (False, "timed out")
        # send() is the bool-only wrapper around the same path.
        with caplog.at_level(logging.ERROR, logger="app.notifiers.telegram"):
            assert _run(telegram.send(BOT, "42", "hi")) is False
    assert any("Telegram send failed" in r.getMessage() for r in caplog.records)


# ── Telegram: get_updates ───────────────────────────────────────────────────
def test_telegram_get_updates_returns_result_and_sends_params():
    updates = [_update("alice", 1)]
    with respx.mock:
        route = respx.get(host=TG_HOST, path=_tg_path("getUpdates")).mock(
            return_value=httpx.Response(200, json={"ok": True, "result": updates}))
        assert _run(telegram.get_updates(BOT)) == updates
    params = route.calls.last.request.url.params
    assert params["limit"] == "100" and params["timeout"] == "0"


@pytest.mark.parametrize(
    "response",
    [httpx.Response(200, json={"ok": False}), httpx.Response(401, json={"ok": False})],
    ids=["ok-false", "http-401"],
)
def test_telegram_get_updates_returns_empty_list_on_api_failure(response):
    with respx.mock:
        respx.get(host=TG_HOST, path=_tg_path("getUpdates")).mock(return_value=response)
        assert _run(telegram.get_updates(BOT)) == []


def test_telegram_get_updates_returns_empty_list_and_logs_on_exception(caplog):
    with respx.mock:
        respx.get(host=TG_HOST, path=_tg_path("getUpdates")).mock(side_effect=httpx.ConnectError("down"))
        with caplog.at_level(logging.ERROR, logger="app.notifiers.telegram"):
            assert _run(telegram.get_updates(BOT)) == []
    assert any("getUpdates failed" in r.getMessage() for r in caplog.records)


# ── Telegram: get_me + cache ────────────────────────────────────────────────
# The getMe cache is module state shared by the whole test session. Each test
# uses its own bot token, so no test depends on (or clears) another's entries.
def _get_me_route(token_pattern, result):
    return respx.get(host=TG_HOST, path__regex=rf"^/bot{token_pattern}/getMe$").mock(
        return_value=httpx.Response(200, json={"ok": True, "result": result}))


def test_telegram_get_me_caches_result():
    token = f"701:cache-hit-{uuid.uuid4().hex}"  # unique per run: the cache is shared
    me = {"id": 7, "username": "notify_bot"}
    with respx.mock:
        route = _get_me_route(token, me)
        assert _run(telegram.get_me(token)) == me
        assert _run(telegram.get_me(token)) == me
    assert route.call_count == 1  # second call served from the cache


def test_telegram_get_me_refetches_after_cache_expiry(monkeypatch):
    token = f"702:cache-ttl-{uuid.uuid4().hex}"
    clock = {"t": 1000.0}
    monkeypatch.setattr(telegram.time, "monotonic", lambda: clock["t"])
    with respx.mock:
        route = _get_me_route(token, {"id": 7})
        _run(telegram.get_me(token))
        clock["t"] += 59  # still within the 60s TTL
        _run(telegram.get_me(token))
        assert route.call_count == 1
        clock["t"] += 2  # past the TTL
        _run(telegram.get_me(token))
    assert route.call_count == 2


def test_telegram_get_me_evicts_entry_closest_to_expiry_when_cache_full(monkeypatch):
    # Filling the cache is the point of this test, so it gets an empty cache of
    # its own (put back afterwards) instead of 50 entries that would outlive it
    # and crowd out every later test's tokens. Behaviour is still observed only
    # through getMe requests.
    monkeypatch.setattr(telegram, "_getme_cache", {})
    clock = {"t": 1000.0}
    monkeypatch.setattr(telegram.time, "monotonic", lambda: clock["t"])
    tokens = [f"8{i:02d}:evict" for i in range(51)]
    with respx.mock:
        route = _get_me_route(r"8\d\d:evict", {"id": 1})
        for token in tokens[:50]:
            _run(telegram.get_me(token))
            clock["t"] += 1  # tokens[0] is the first to expire
        assert route.call_count == 50

        _run(telegram.get_me(tokens[50]))  # cache full -> tokens[0] is evicted
        assert route.call_count == 51
        _run(telegram.get_me(tokens[1]))  # still cached
        assert route.call_count == 51
        _run(telegram.get_me(tokens[0]))  # evicted -> fetched again
        assert route.call_count == 52


@pytest.mark.parametrize(
    "response",
    [httpx.Response(200, json={"ok": False}), httpx.Response(401, json={"ok": False})],
    ids=["ok-false", "http-401"],
)
def test_telegram_get_me_returns_none_and_does_not_cache_failure(response):
    token = "703:cache-miss"
    with respx.mock:
        route = respx.get(host=TG_HOST, path=f"/bot{token}/getMe").mock(return_value=response)
        assert _run(telegram.get_me(token)) is None
        assert _run(telegram.get_me(token)) is None
    assert route.call_count == 2


def test_telegram_get_me_returns_none_and_logs_on_exception(caplog):
    token = "704:cache-error"
    with respx.mock:
        respx.get(host=TG_HOST, path=f"/bot{token}/getMe").mock(side_effect=httpx.ConnectError("down"))
        with caplog.at_level(logging.ERROR, logger="app.notifiers.telegram"):
            assert _run(telegram.get_me(token)) is None
    assert any("getMe failed" in r.getMessage() for r in caplog.records)


# ── Telegram: resolve_chat_id fallback to getUpdates ────────────────────────
def test_resolve_chat_id_falls_back_to_get_updates_case_insensitive(caplog):
    updates = [
        {"update_id": 1},  # no message at all
        _update("someone_else", 11),
        _update("Alice", 22, key="edited_message"),
    ]
    with respx.mock:
        respx.get(host=TG_HOST, path=_tg_path("getChat")).mock(
            return_value=httpx.Response(400, json={"ok": False, "description": "chat not found"}))
        updates_route = respx.get(host=TG_HOST, path=_tg_path("getUpdates")).mock(
            return_value=httpx.Response(200, json={"ok": True, "result": updates}))
        with caplog.at_level(logging.WARNING, logger="app.notifiers.telegram"):
            assert _run(telegram.resolve_chat_id(BOT, "@alice")) == "22"
    assert updates_route.called
    assert any("getChat failed for @alice" in r.getMessage() for r in caplog.records)


def test_resolve_chat_id_falls_back_when_get_chat_ok_false():
    with respx.mock:
        respx.get(host=TG_HOST, path=_tg_path("getChat")).mock(
            return_value=httpx.Response(200, json={"ok": False}))
        respx.get(host=TG_HOST, path=_tg_path("getUpdates")).mock(
            return_value=httpx.Response(200, json={"ok": True, "result": [_update("bob", 5)]}))
        assert _run(telegram.resolve_chat_id(BOT, "@bob")) == "5"


def test_resolve_chat_id_falls_back_when_get_chat_raises(caplog):
    with respx.mock:
        respx.get(host=TG_HOST, path=_tg_path("getChat")).mock(side_effect=httpx.ConnectError("down"))
        respx.get(host=TG_HOST, path=_tg_path("getUpdates")).mock(
            return_value=httpx.Response(200, json={"ok": True, "result": [_update("bob", 5)]}))
        with caplog.at_level(logging.ERROR, logger="app.notifiers.telegram"):
            assert _run(telegram.resolve_chat_id(BOT, "@bob")) == "5"
    assert any("resolve_chat_id failed" in r.getMessage() for r in caplog.records)


def test_resolve_chat_id_returns_none_when_no_update_matches():
    updates = [
        _update("bob", 5),
        _update("carol", None),  # matching username but no id -> ignored
    ]
    with respx.mock:
        respx.get(host=TG_HOST, path=_tg_path("getChat")).mock(return_value=httpx.Response(400))
        respx.get(host=TG_HOST, path=_tg_path("getUpdates")).mock(
            return_value=httpx.Response(200, json={"ok": True, "result": updates}))
        assert _run(telegram.resolve_chat_id(BOT, "@carol")) is None


def test_resolve_chat_id_empty_handle_skips_get_updates():
    with respx.mock:
        respx.get(host=TG_HOST, path=_tg_path("getChat")).mock(return_value=httpx.Response(400))
        updates_route = respx.get(host=TG_HOST, path=_tg_path("getUpdates")).mock(
            return_value=httpx.Response(200, json={"ok": True, "result": []}))
        assert _run(telegram.resolve_chat_id(BOT, "@")) is None
    assert not updates_route.called


# ── Mattermost ──────────────────────────────────────────────────────────────
def test_mattermost_dm_sends_both_user_ids_with_bearer_token():
    with respx.mock:
        respx.get(f"{MM}/api/v4/users/me").mock(return_value=httpx.Response(200, json={"id": "me-id"}))
        respx.get(f"{MM}/api/v4/users/username/max").mock(
            return_value=httpx.Response(200, json={"id": "max-id"}))
        dm = respx.post(f"{MM}/api/v4/channels/direct").mock(
            return_value=httpx.Response(201, json={"id": "dm-id"}))
        # trailing slash on base and whitespace around target are normalised
        assert _run(mattermost.resolve_channel_id(f"{MM}/", "tok", "  @max ")) == "dm-id"
    req = dm.calls.last.request
    assert json.loads(req.content) == ["me-id", "max-id"]
    assert req.headers["Authorization"] == "Bearer tok"


@pytest.mark.parametrize(
    "me_status, user_status",
    [(401, 200), (200, 404)],
    ids=["me-fails", "user-fails"],
)
def test_mattermost_dm_user_lookup_failure_returns_none(caplog, me_status, user_status):
    with respx.mock:
        respx.get(f"{MM}/api/v4/users/me").mock(return_value=httpx.Response(me_status, json={"id": "me"}))
        respx.get(f"{MM}/api/v4/users/username/ghost").mock(
            return_value=httpx.Response(user_status, json={"id": "gh"}))
        dm = respx.post(f"{MM}/api/v4/channels/direct").mock(return_value=httpx.Response(201, json={"id": "x"}))
        with caplog.at_level(logging.ERROR, logger="app.notifiers.mattermost"):
            assert _run(mattermost.resolve_channel_id(MM, "tok", "@ghost")) is None
    assert not dm.called
    assert any(
        f"user lookup failed: me={me_status} user={user_status}" in r.getMessage() for r in caplog.records
    )


def test_mattermost_dm_creation_failure_returns_none(caplog):
    with respx.mock:
        respx.get(f"{MM}/api/v4/users/me").mock(return_value=httpx.Response(200, json={"id": "me"}))
        respx.get(f"{MM}/api/v4/users/username/max").mock(return_value=httpx.Response(200, json={"id": "mx"}))
        respx.post(f"{MM}/api/v4/channels/direct").mock(return_value=httpx.Response(403, text="no permission"))
        with caplog.at_level(logging.ERROR, logger="app.notifiers.mattermost"):
            assert _run(mattermost.resolve_channel_id(MM, "tok", "@max")) is None
    assert any("create DM failed 403: no permission" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("target", ["@", "  @  "])
def test_mattermost_dm_without_username_makes_no_request(caplog, target):
    with respx.mock as router:
        with caplog.at_level(logging.ERROR, logger="app.notifiers.mattermost"):
            assert _run(mattermost.resolve_channel_id(MM, "tok", target)) is None
    assert router.calls.call_count == 0
    assert not caplog.records


@pytest.mark.parametrize("target", ["town-square", "#town-square", "~town-square"])
def test_mattermost_resolve_channel_by_name_strips_prefix(target):
    with respx.mock:
        route = respx.get(f"{MM}/api/v4/teams/name/acme/channels/name/town-square").mock(
            return_value=httpx.Response(200, json={"id": "chan-id"}))
        assert _run(mattermost.resolve_channel_id(MM, "tok", target, team="acme")) == "chan-id"
    assert route.calls.last.request.headers["Authorization"] == "Bearer tok"


def test_mattermost_resolve_channel_by_name_not_found(caplog):
    with respx.mock:
        respx.get(f"{MM}/api/v4/teams/name/acme/channels/name/nope").mock(
            return_value=httpx.Response(404, text="not found"))
        with caplog.at_level(logging.ERROR, logger="app.notifiers.mattermost"):
            assert _run(mattermost.resolve_channel_id(MM, "tok", "nope", team="acme")) is None
    assert any("channel lookup failed 404: not found" in r.getMessage() for r in caplog.records)


def test_mattermost_resolve_channel_needs_team_logs_error(caplog):
    with respx.mock:
        with caplog.at_level(logging.ERROR, logger="app.notifiers.mattermost"):
            assert _run(mattermost.resolve_channel_id(MM, "tok", "general")) is None
    assert any("'general' needs a team" in r.getMessage() for r in caplog.records)


def test_mattermost_resolve_channel_returns_none_on_exception(caplog):
    with respx.mock:
        respx.get(f"{MM}/api/v4/teams/name/acme/channels/name/general").mock(
            side_effect=httpx.ConnectError("down"))
        with caplog.at_level(logging.ERROR, logger="app.notifiers.mattermost"):
            assert _run(mattermost.resolve_channel_id(MM, "tok", "general", team="acme")) is None
    assert any("resolve_channel_id failed" in r.getMessage() for r in caplog.records)


# ── Mattermost: get_me ──────────────────────────────────────────────────────
@pytest.mark.parametrize("base, token", [("", "tok"), (MM, "")])
def test_mattermost_get_me_missing_args_returns_none_without_request(base, token):
    with respx.mock:
        # get_me swallows transport errors, so catch every request and check none was made.
        any_request = respx.route().mock(return_value=httpx.Response(500))
        assert _run(mattermost.get_me(base, token)) is None
    assert not any_request.called


def test_mattermost_get_me_success():
    with respx.mock:
        route = respx.get(f"{MM}/api/v4/users/me").mock(
            return_value=httpx.Response(200, json={"id": "u1", "username": "bot"}))
        assert _run(mattermost.get_me(f"{MM}/", "tok")) == {"id": "u1", "username": "bot"}
    assert route.calls.last.request.headers["Authorization"] == "Bearer tok"


def test_mattermost_get_me_http_error_returns_none(caplog):
    with respx.mock:
        respx.get(f"{MM}/api/v4/users/me").mock(return_value=httpx.Response(401, text="invalid token"))
        with caplog.at_level(logging.ERROR, logger="app.notifiers.mattermost"):
            assert _run(mattermost.get_me(MM, "bad")) is None
    assert any("get_me 401: invalid token" in r.getMessage() for r in caplog.records)


def test_mattermost_get_me_exception_returns_none(caplog):
    with respx.mock:
        respx.get(f"{MM}/api/v4/users/me").mock(side_effect=httpx.ConnectError("down"))
        with caplog.at_level(logging.ERROR, logger="app.notifiers.mattermost"):
            assert _run(mattermost.get_me(MM, "tok")) is None
    assert any("get_me failed" in r.getMessage() for r in caplog.records)


# ── Mattermost: send ────────────────────────────────────────────────────────
def test_mattermost_send_payload_and_headers():
    with respx.mock:
        route = respx.post(f"{MM}/api/v4/posts").mock(return_value=httpx.Response(201, json={"id": "p"}))
        assert _run(mattermost.send(f"{MM}/", "tok", "chan", "msg")) is True
    req = route.calls.last.request
    assert json.loads(req.content) == {"channel_id": "chan", "message": "msg"}
    assert req.headers["Authorization"] == "Bearer tok"


def test_mattermost_send_http_error_returns_false(caplog):
    with respx.mock:
        respx.post(f"{MM}/api/v4/posts").mock(return_value=httpx.Response(403, text="forbidden"))
        with caplog.at_level(logging.ERROR, logger="app.notifiers.mattermost"):
            assert _run(mattermost.send(MM, "tok", "chan", "msg")) is False
    assert any("mattermost send 403: forbidden" in r.getMessage() for r in caplog.records)


def test_mattermost_send_exception_returns_false(caplog):
    with respx.mock:
        respx.post(f"{MM}/api/v4/posts").mock(side_effect=httpx.ConnectError("down"))
        with caplog.at_level(logging.ERROR, logger="app.notifiers.mattermost"):
            assert _run(mattermost.send(MM, "tok", "chan", "msg")) is False
    assert any("mattermost send failed" in r.getMessage() for r in caplog.records)


# ── Email (SMTP) ────────────────────────────────────────────────────────────
class _FakeSMTP:
    instances = []

    def __init__(self, host, port, timeout=None):
        self.host, self.port = host, port
        self.tls = False
        self.logged_in = None
        self.sent = []
        _FakeSMTP.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def starttls(self):
        self.tls = True

    def login(self, user, password):
        self.logged_in = (user, password)

    def send_message(self, msg):
        self.sent.append(msg)


def test_email_send_success(monkeypatch):
    _FakeSMTP.instances = []
    monkeypatch.setattr("smtplib.SMTP", _FakeSMTP)
    ok = _run(email_notifier.send(
        "smtp.x", 587, "u", "p", "from@x", True, "to@x", "Subj", "Body"))
    assert ok is True
    inst = _FakeSMTP.instances[-1]
    assert inst.tls is True and inst.logged_in == ("u", "p")
    assert inst.sent[0]["To"] == "to@x" and inst.sent[0]["Subject"] == "Subj"


def test_email_send_failure(monkeypatch):
    class _BadSMTP(_FakeSMTP):
        def send_message(self, msg):
            raise OSError("smtp down")
    monkeypatch.setattr("smtplib.SMTP", _BadSMTP)
    assert _run(email_notifier.send("smtp.x", 587, None, None, "from@x", False, "to@x", "S", "B")) is False
