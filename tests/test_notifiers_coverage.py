"""Error-path and fallback coverage for the HTTP notifiers.

Complements tests/test_notifiers.py: same transport-level mocking with respx,
but focused on the branches that file leaves out (non-2xx responses, transport
exceptions, Telegram's getUpdates fallback and getMe cache, Mattermost channel
lookups and get_me).
"""
import asyncio
import json
import logging

import httpx
import pytest
import respx

from app.notifiers import discord, mattermost, ntfy, slack, telegram

TG_HOST = "api.telegram.org"
BOT = "123:abc"
MM = "https://mm.test"


def _run(coro):
    return asyncio.run(coro)


def _tg_path(method: str) -> str:
    return f"/bot{BOT}/{method}"


def _update(username, chat_id, key="message"):
    return {"update_id": 1, key: {"chat": {"id": chat_id, "username": username}}}


@pytest.fixture(autouse=True)
def clear_getme_cache():
    telegram._getme_cache.clear()
    yield
    telegram._getme_cache.clear()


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
def test_telegram_get_me_caches_result():
    me = {"id": 7, "username": "notify_bot"}
    with respx.mock:
        route = respx.get(host=TG_HOST, path=_tg_path("getMe")).mock(
            return_value=httpx.Response(200, json={"ok": True, "result": me}))
        assert _run(telegram.get_me(BOT)) == me
        assert _run(telegram.get_me(BOT)) == me
    assert route.call_count == 1  # second call served from the cache
    assert telegram._getme_cache[BOT][0] == me


def test_telegram_get_me_refetches_after_cache_expiry(monkeypatch):
    clock = {"t": 1000.0}
    monkeypatch.setattr(telegram.time, "monotonic", lambda: clock["t"])
    with respx.mock:
        route = respx.get(host=TG_HOST, path=_tg_path("getMe")).mock(
            return_value=httpx.Response(200, json={"ok": True, "result": {"id": 7}}))
        _run(telegram.get_me(BOT))
        clock["t"] += 61  # past the 60s TTL
        _run(telegram.get_me(BOT))
    assert route.call_count == 2


def test_telegram_get_me_evicts_oldest_entry_when_cache_full(monkeypatch):
    monkeypatch.setattr(telegram.time, "monotonic", lambda: 0.0)
    # 50 live entries; "tok-0" expires first.
    for i in range(50):
        telegram._getme_cache[f"tok-{i}"] = ({"id": i}, 100.0 + i)
    with respx.mock:
        respx.get(host=TG_HOST, path=_tg_path("getMe")).mock(
            return_value=httpx.Response(200, json={"ok": True, "result": {"id": 999}}))
        assert _run(telegram.get_me(BOT)) == {"id": 999}
    assert len(telegram._getme_cache) == 50
    assert "tok-0" not in telegram._getme_cache
    assert BOT in telegram._getme_cache and "tok-1" in telegram._getme_cache


@pytest.mark.parametrize(
    "response",
    [httpx.Response(200, json={"ok": False}), httpx.Response(401, json={"ok": False})],
    ids=["ok-false", "http-401"],
)
def test_telegram_get_me_returns_none_and_does_not_cache_failure(response):
    with respx.mock:
        respx.get(host=TG_HOST, path=_tg_path("getMe")).mock(return_value=response)
        assert _run(telegram.get_me(BOT)) is None
    assert BOT not in telegram._getme_cache


def test_telegram_get_me_returns_none_and_logs_on_exception(caplog):
    with respx.mock:
        respx.get(host=TG_HOST, path=_tg_path("getMe")).mock(side_effect=httpx.ConnectError("down"))
        with caplog.at_level(logging.ERROR, logger="app.notifiers.telegram"):
            assert _run(telegram.get_me(BOT)) is None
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


# ── Mattermost: resolve_channel_id ──────────────────────────────────────────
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
    with respx.mock:  # any request would raise: no routes registered
        assert _run(mattermost.get_me(base, token)) is None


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
