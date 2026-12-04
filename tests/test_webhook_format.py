"""Unit tests for the pure formatting/classification helpers in webhook.py."""
import asyncio

import httpx
import pytest
import respx

from app.routes.webhook import (
    _camel_to_words,
    _classify,
    _derive_status,
    _extract_commit,
    _format_message,
    _is_error,
    _resolve_version,
    _short_commit,
    _strip_html,
    _to_markdown,
    _to_slack,
)


def test_to_slack_converts_to_mrkdwn():
    html = '<b>Title</b> <i>x</i> <code>c</code> <a href="https://e.example">link</a>'
    assert _to_slack(html) == "*Title* x `c` <https://e.example|link>"


def test_to_slack_stray_angle_bracket_keeps_the_link():
    body = 'Env: prod <eu\nURL: <a href="https://x.example">https://x.example</a>'
    assert _to_slack(body) == "Env: prod <eu\nURL: <https://x.example|https://x.example>"


def test_to_slack_only_links_plain_http_urls():
    # A non-http "URL" must not become a Slack control sequence like <!channel>.
    assert _to_slack('<a href="!channel">!channel</a>') == "!channel"
    assert _to_slack('<a href="https://x/a|b">t</a>') == "t"
    assert _to_slack('<a href="https://x.example">a>b</a>') == "<https://x.example|a&gt;b>"


class TestClassify:
    def test_deployment(self):
        assert _classify({"event": "deployment_success", "application_uuid": "x"}) == "deployment"
        assert _classify({"event": "deployment_failed"}) == "deployment"
        assert _classify({"event": "status_changed"}) == "deployment"

    def test_scheduled_task(self):
        assert _classify({"event": "task_success", "task_uuid": "t"}) == "scheduled_task"
        assert _classify({"event": "task_failed"}) == "scheduled_task"
        assert _classify({"task_name": "nightly"}) == "scheduled_task"  # no event field

    def test_server(self):
        assert _classify({"event": "backup_failed"}) == "server"
        assert _classify({"event": "docker_cleanup_success"}) == "server"
        assert _classify({"event": "high_disk_usage"}) == "server"
        assert _classify({"server_uuid": "s"}) == "server"  # no event field

    def test_other(self):
        assert _classify({"status": "finished"}) == "other"
        assert _classify({}) == "other"


class TestIsError:
    def test_error_status(self):
        assert _is_error({"status": "failed"}) is True
        assert _is_error({"status": "cancelled-by-user"}) is True

    def test_non_error_status(self):
        assert _is_error({"status": "finished"}) is False
        assert _is_error({"status": "success"}) is False

    def test_error_word_in_type(self):
        assert _is_error({"type": "DeploymentFailed"}) is True

    def test_error_word_in_message(self):
        assert _is_error({"message": "container crash detected"}) is True

    def test_clean_payload(self):
        assert _is_error({"type": "DeploymentSuccess", "message": "all good"}) is False

    # Explicit signals (status, event/type suffix, success bool) decide; words
    # in the message never turn a success signal into an error.
    def test_success_event_with_error_like_message(self):
        assert _is_error({"event": "deployment_success", "message": "download finished"}) is False
        assert _is_error({"event": "deployment_success", "success": True,
                          "message": "error budget fine, timeout raised"}) is False

    def test_success_bool_beats_message_words(self):
        assert _is_error({"success": True, "message": "container crash recovered"}) is False
        assert _is_error({"success": False, "message": "all good"}) is True

    def test_explicit_status_beats_message_words(self):
        assert _is_error({"status": "finished", "message": "error"}) is False
        assert _is_error({"status": "running", "message": "server down"}) is False

    def test_coolify_server_events(self):
        assert _is_error({"event": "backup_failed", "server_name": "s"}) is True
        assert _is_error({"event": "backup_success", "message": "backup failed? no"}) is False
        assert _is_error({"event": "docker_cleanup_failed"}) is True
        assert _is_error({"event": "docker_cleanup_success",
                          "message": "removed 3 stopped containers, shutdown of old ones done"}) is False
        assert _is_error({"event": "task_failed"}) is True

    def test_alert_events(self):
        # No failure suffix (or even success=true), but these need attention:
        # they must pass errors_only regardless of how the message is worded.
        assert _is_error({"event": "high_disk_usage", "message": "Disk usage at 91%"}) is True
        assert _is_error({"event": "high_disk_usage", "success": False, "server_name": "s"}) is True
        assert _is_error({"type": "HighDiskUsage"}) is True
        assert _is_error({"event": "backup_success_with_s3_warning", "success": True,
                          "message": "Database backup succeeded locally, S3 upload failed"}) is True

    def test_unknown_status_value_is_not_decisive(self):
        assert _is_error({"status": "errored", "message": "build failed"}) is True
        assert _is_error({"status": 500, "message": "Internal Server Error"}) is True
        assert _is_error({"status": "queued", "event": "deployment_failed"}) is True
        assert _is_error({"status": "queued"}) is False

    def test_suffix_on_type_when_event_has_none(self):
        assert _is_error({"event": "status_changed", "type": "DeploymentFailed"}) is True
        assert _is_error({"event": "status_changed", "type": "DeploymentSuccess",
                          "message": "was down"}) is False

    def test_suffix_separators_and_cancelled(self):
        assert _is_error({"event": "deployment-failed"}) is True
        assert _is_error({"event": "deployment.succeeded", "message": "error"}) is False
        assert _is_error({"event": "deployment_cancelled"}) is True
        assert _is_error({"event": "deployment_canceled"}) is True

    def test_camel_case_type_suffix(self):
        assert _is_error({"type": "ServerBackupFinished", "message": "error log rotated"}) is False

    def test_word_fallback_needs_whole_words(self):
        assert _is_error({"message": "graceful shutdown complete"}) is False
        assert _is_error({"message": "download finished"}) is False
        assert _is_error({"message": "failover complete"}) is False
        assert _is_error({"message": "errorless run"}) is False
        assert _is_error({"message": "zero downtime rollout"}) is False
        assert _is_error({"message": "error_tracker started"}) is False

    def test_word_fallback_inflections(self):
        for msg in ("build failed", "it fails", "failing healthcheck", "disk failure",
                    "finished with errors", "an error", "task errored", "erroring",
                    "2 healthcheck failures", "critical", "app crashed", "crash loop",
                    "server down", "timeout", "request timeouts", "request timed out",
                    "timed-out"):
            assert _is_error({"message": msg}) is True, msg

    def test_word_fallback_splits_identifiers(self):
        assert _is_error({"event": "server_down"}) is True
        assert _is_error({"type": "ContainerCrashed"}) is True
        assert _is_error({"event": "status_changed", "message": "running"}) is False

    def test_non_string_fields(self):
        assert _is_error({"event": 5, "message": {"detail": "error"}}) is True
        assert _is_error({"success": "true", "message": None}) is False


class TestCamelToWords:
    def test_splits_camel_case(self):
        assert _camel_to_words("ServerBackupFinished") == "Server Backup Finished"

    def test_single_word_unchanged(self):
        assert _camel_to_words("Backup") == "Backup"


class TestStripHtml:
    def test_strips_tags_and_keeps_link_text(self):
        html = '<b>Title</b> <code>status</code> <a href="http://x">link</a>'
        assert _strip_html(html) == "Title status link"


class TestHtmlEscaping:
    """Payload values land in a Telegram ``parse_mode: HTML`` body, so every
    one of them must be escaped; the plain-text and Markdown channels must get
    the original characters back, never entities."""

    HOSTILE = {
        "event": "deployment_failed",
        "application_name": 'api <v2> & "beta"',
        "project": "shop & co",
        "environment": "prod<1>",
        "message": "Build error: exit code < 0 & retry",
        "deployment_url": 'https://coolify.example/d?a=1&b="x"onclick=\'y\'',
    }

    def test_app_event_body_escapes_every_payload_value(self):
        _, body = _format_message(self.HOSTILE, version=("<tag>&", False))
        assert body == (
            "<b>shop &amp; co — api &lt;v2&gt; &amp; \"beta\"</b>  ❌ <code>failed</code>\n"
            "Version: <code>&lt;tag&gt;&amp;</code>\n"
            "Env: prod&lt;1&gt;\n"
            'URL: <a href="https://coolify.example/d?a=1&amp;b=&quot;x&quot;onclick=&#x27;y&#x27;">'
            "https://coolify.example/d?a=1&amp;b=\"x\"onclick='y'</a>\n"
            "\nBuild error: exit code &lt; 0 &amp; retry"
        )

    def test_explicit_status_is_escaped(self):
        _, body = _format_message({"status": "<odd>", "application_name": "x"})
        assert "<code>&lt;odd&gt;</code>" in body

    def test_title_stays_plain_text(self):
        # The title goes to e-mail subjects and ntfy titles, never to Telegram.
        title, _ = _format_message(self.HOSTILE)
        assert title == '❌ shop & co — api <v2> & "beta": failed'

    def test_server_event_body_escapes_every_payload_value(self):
        title, body = _format_message({
            "server_name": "edge<1>",
            "type": "Backup<Failed>",
            "url": 'https://c.example/s?x=1&y="2"',
            "message": "disk < 5% & rising",
        })
        assert title == "❌ edge<1>: Backup<Failed>"
        assert body == (
            "<b>edge&lt;1&gt;</b>  ❌\n"
            "<code>Backup&lt;Failed&gt;</code>\n"
            '<a href="https://c.example/s?x=1&amp;y=&quot;2&quot;">https://c.example/s?x=1&amp;y="2"</a>\n'
            "\ndisk &lt; 5% &amp; rising"
        )

    @pytest.mark.parametrize("url", [
        "javascript:alert(1)",
        " JavaScript:alert(1)",
        "java\tscript:alert(1)",
        "data:text/html,<script>alert(1)</script>",
        "vbscript:msgbox(1)",
        "https://[broken",  # unparsable: urlsplit raises ValueError
        "<javascript:alert(1)>",  # CommonMark reads <...> as the link target
        "\u00a0javascript:alert(1)",
        "\ufeffjavascript:alert(1)",
        "ftp://files.example/x",
        'https://c.example/"><b>pwn</b>',  # angle brackets never go into an href
    ])
    def test_unsafe_url_scheme_is_not_linked(self, url):
        _, app_body = _format_message({"status": "success", "application_name": "x", "deployment_url": url})
        _, srv_body = _format_message({"server_name": "s", "url": url})
        for body in (app_body, srv_body):
            assert "<a " not in body
            assert "<script>" not in body
        assert _strip_html(app_body).splitlines()[1] == f"URL: {url}"

    @pytest.mark.parametrize("url", [
        "https://a.example/x", "http://a.example", "HTTPS://A.example", "a.example/path",
        "localhost:3000", "myapp.internal:8080/health", "10.0.0.1:8080",
    ])
    def test_safe_url_is_linked(self, url):
        _, body = _format_message({"status": "success", "application_name": "x", "deployment_url": url})
        assert f'<a href="{url}">{url}</a>' in body

    def test_plain_text_has_no_entities(self):
        _, body = _format_message(self.HOSTILE, version=("<tag>&", False))
        assert _strip_html(body) == (
            'shop & co — api <v2> & "beta"  ❌ failed\n'
            "Version: <tag>&\n"
            "Env: prod<1>\n"
            'URL: https://coolify.example/d?a=1&b="x"onclick=\'y\'\n'
            "\nBuild error: exit code < 0 & retry"
        )

    def test_markdown_has_no_entities(self):
        _, body = _format_message(self.HOSTILE)
        assert _to_markdown(body) == (
            '**shop & co — api <v2> & "beta"**  ❌ `failed`\n'
            "Env: prod<1>\n"
            'URL: [https://coolify.example/d?a=1&b="x"onclick=\'y\']'
            '(https://coolify.example/d?a=1&b="x"onclick=\'y\')\n'
            "\nBuild error: exit code < 0 & retry"
        )

    def test_literal_entity_text_survives_round_trip(self):
        # A message that itself contains "&lt;" must not be unescaped twice.
        _, body = _format_message({"status": "success", "application_name": "x", "message": "a &lt; b"})
        assert body.endswith("\na &amp;lt; b")
        assert _strip_html(body).endswith("\na &lt; b")
        assert _to_markdown(body).endswith("\na &lt; b")


class TestSlackText:
    def test_slack_control_characters_stay_escaped(self):
        # Slack reads raw <!channel>, <@U1> and <url|label> as mentions and
        # links; it wants &, < and > as entities and shows them decoded.
        _, body = _format_message({
            "status": "failed", "application_name": "api",
            "message": "<!channel> broke <@U1> <https://evil.example|https://ok.example> & more",
        })
        text = _to_slack(body)
        assert "<" not in text and ">" not in text
        assert text.endswith(
            "\n&lt;!channel&gt; broke &lt;@U1&gt; "
            "&lt;https://evil.example|https://ok.example&gt; &amp; more"
        )

    def test_slack_keeps_mrkdwn_structure(self):
        _, body = _format_message({"status": "failed", "application_name": "api"})
        assert _to_slack(body) == "*api*  ❌ `failed`"

    def test_slack_link_is_not_escaped_twice(self):
        url = "https://x.example/?a=1&b=2"
        _, body = _format_message({"status": "success", "application_name": "x", "deployment_url": url})
        esc = "https://x.example/?a=1&amp;b=2"
        assert _to_slack(body).endswith(f"\nURL: <{esc}|{esc}>")

    def test_slack_unsafe_or_odd_url_is_text(self):
        for url in ("javascript:alert(1)", 'https://x.example/"<!channel>'):
            _, body = _format_message({"status": "success", "application_name": "x", "deployment_url": url})
            text = _to_slack(body)
            assert "<!channel>" not in text
            assert text.count("<") == 0

    def test_slack_links_upper_case_scheme(self):
        _, body = _format_message({"status": "success", "application_name": "x", "deployment_url": "HTTPS://x.example"})
        assert _to_slack(body).endswith("\nURL: <HTTPS://x.example|HTTPS://x.example>")

    def test_slack_nul_in_payload_is_not_a_placeholder(self):
        _, body = _format_message({
            "status": "success", "application_name": "x",
            "deployment_url": "https://x.example", "message": "\x000\x00",
        })
        assert _to_slack(body).endswith("\n0")


class TestFormatMessage:
    def test_application_event(self):
        title, body = _format_message(
            {"status": "finished", "application_name": "web", "project_name": "proj"}
        )
        assert title.startswith("✅")
        assert "proj" in title and "web" in title
        assert "finished" in body

    def test_failed_application_event(self):
        title, _ = _format_message({"status": "failed", "application_name": "api"})
        assert title.startswith("❌")

    def test_fallback_name_when_no_app_name(self):
        # Scheduled-task failures carry no application_name — use resolved project.
        title, _ = _format_message({"status": "failed"}, fallback_name="my-proj")
        assert "my-proj" in title
        assert "unknown app" not in title

    def test_server_event(self):
        title, body = _format_message(
            {"server_name": "node1", "type": "ServerBackupFinished"}
        )
        assert "node1" in title
        assert "Server Backup Finished" in body

    def test_coolify_deploy_success_real_payload(self):
        # Real Coolify deployment webhook: no status/type, uses event/success
        # and the real key names project/environment/deployment_url.
        title, body = _format_message(
            {
                "event": "deployment_success",
                "success": True,
                "message": "New version successfully deployed",
                "application_name": "Engine",
                "project": "gentle-season",
                "environment": "production",
                "deployment_url": "https://coolify/deploy/abc",
            }
        )
        assert title.startswith("✅")
        assert "unknown" not in title.lower()
        assert "Engine" in title and "gentle-season" in title
        assert "success" in body
        assert "production" in body

    def test_coolify_deploy_failed_real_payload(self):
        title, _ = _format_message(
            {
                "event": "deployment_failed",
                "success": False,
                "message": "Deployment failed",
                "application_name": "Engine",
            }
        )
        assert title.startswith("❌")
        assert "unknown" not in title.lower()

    def test_deploy_success_via_message_only(self):
        # No event, no success bool — derive from message text.
        title, _ = _format_message(
            {"message": "New version successfully deployed", "application_name": "x"}
        )
        assert title.startswith("✅")

    def test_commit_shown_in_body(self):
        _, body = _format_message(
            {"status": "success", "application_name": "x"}, version=("ab12cd3", True)
        )
        assert "Commit: " in body
        assert "ab12cd3" in body

    def test_version_tag_shown_in_body(self):
        _, body = _format_message(
            {"status": "success", "application_name": "x"}, version=("pr-1253", False)
        )
        assert "Version: " in body
        assert "pr-1253" in body
        assert "Commit:" not in body

    def test_no_version_no_line(self):
        _, body = _format_message({"status": "success", "application_name": "x"})
        assert "Commit:" not in body
        assert "Version:" not in body


class TestCommit:
    def test_short_commit_shortens_long_hex(self):
        assert _short_commit("0123456789abcdef0123456789abcdef") == "01234567"

    def test_short_commit_leaves_tag(self):
        assert _short_commit("v1.2.3") == "v1.2.3"

    def test_extract_from_payload_keys(self):
        assert _extract_commit({"git_commit_sha": "deadbeef0123"}) == "deadbeef"
        assert _extract_commit({"version": "v2.0.0"}) == "v2.0.0"

    def test_extract_skips_head_ref(self):
        assert _extract_commit({"commit": "HEAD"}) is None

    def test_extract_none_when_absent(self):
        assert _extract_commit({"application_name": "x"}) is None

    def test_resolve_prefers_payload_over_api(self, monkeypatch):
        async def boom(deployment_uuid):
            raise AssertionError("API must not be called when payload has commit")
        monkeypatch.setattr("app.services.coolify_sync.get_deployment_info", boom)
        out = asyncio.run(_resolve_version({"git_commit_sha": "feedface0011"}))
        assert out == ("feedface", True)

    def test_resolve_real_commit_from_deployment(self, monkeypatch):
        async def fake(deployment_uuid):
            assert deployment_uuid == "dep-1"
            return {"commit": "00aa11bb22cc", "image_tag": "pr-9"}
        monkeypatch.setattr("app.services.coolify_sync.get_deployment_info", fake)
        out = asyncio.run(_resolve_version({"deployment_uuid": "dep-1"}))
        assert out == ("00aa11bb", True)  # commit wins over tag

    def test_resolve_image_tag_fallback(self, monkeypatch):
        async def fake(deployment_uuid):
            return {"commit": None, "image_tag": "pr-1253"}
        monkeypatch.setattr("app.services.coolify_sync.get_deployment_info", fake)
        out = asyncio.run(_resolve_version({"deployment_uuid": "dep-1"}))
        assert out == ("pr-1253", False)  # is_commit False -> "Version" label

    def test_resolve_skips_noise_tag(self, monkeypatch):
        async def fake(deployment_uuid):
            return {"commit": None, "image_tag": "latest"}
        monkeypatch.setattr("app.services.coolify_sync.get_deployment_info", fake)
        out = asyncio.run(_resolve_version({"deployment_uuid": "dep-1"}))
        assert out is None

    def test_resolve_none_when_nothing(self, monkeypatch):
        async def none(deployment_uuid):
            return None
        monkeypatch.setattr("app.services.coolify_sync.get_deployment_info", none)
        out = asyncio.run(_resolve_version({"application_name": "x"}))
        assert out is None

    @pytest.mark.parametrize(
        "response",
        [httpx.Response(500, json={}), httpx.Response(200, json={"commit": "HEAD"})],
        ids=["coolify-error", "no-commit-no-tag"],
    )
    def test_resolve_none_when_deployment_record_yields_nothing(self, override_settings, response):
        override_settings(coolify_base_url="https://cf.example.test", coolify_token="tok")
        with respx.mock:
            route = respx.get("https://cf.example.test/api/v1/deployments/dep-1").mock(return_value=response)
            assert asyncio.run(_resolve_version({"deployment_uuid": "dep-1"})) is None
        assert route.called


class TestDeriveStatus:
    def test_from_success_flag(self):
        assert _derive_status({"success": True}) == "success"
        assert _derive_status({"success": False}) == "failed"

    def test_failure_words_in_message(self):
        assert _derive_status({"message": "Build ERROR in step 3"}) == "failed"
        assert _derive_status({"message": "deploy failed"}) == "failed"

    def test_message_words_are_whole_words(self):
        assert _derive_status({"message": "failover complete"}) == "unknown"
        assert _derive_status({"message": "errorless run"}) == "unknown"
        assert _derive_status({"message": "Task errored"}) == "failed"
        assert _derive_status({"message": "New version successfully deployed"}) == "success"
        assert _derive_status({"message": "App redeployed"}) == "success"
        # Success words win over failure words, as before.
        assert _derive_status({"message": "Deployed successfully with no errors"}) == "success"
        # down/timeout make an alarm (see _is_error) but not a "failed" title.
        assert _derive_status({"message": "Timeout raised to 60s"}) == "unknown"

    def test_camel_case_type_suffix(self):
        assert _derive_status({}, "DeploymentFailed") == "failed"
        assert _derive_status({}, "DeploymentSuccess") == "success"
        assert _derive_status({}, "StatusChanged") == "StatusChanged"
        assert _derive_status({"event": "deployment-cancelled"}) == "cancelled"


class TestServerEventFormatting:
    def test_without_type_uses_message_once_and_links_url(self):
        title, body = _format_message({
            "server_name": "edge-1",
            "message": "Docker cleanup finished",
            "url": "https://coolify.example/server/1",
        })
        assert title == "✅ edge-1: Docker cleanup finished"
        # The label equals the message, so it is not repeated as a <code> line.
        assert body == (
            "<b>edge-1</b>  ✅\n"
            '<a href="https://coolify.example/server/1">https://coolify.example/server/1</a>\n'
            "\nDocker cleanup finished"
        )

    def test_with_type_and_message_shows_both(self):
        title, body = _format_message({
            "server_uuid": "srv-9", "type": "BackupFailed", "message": "disk full",
        })
        assert title == "❌ srv-9: Backup Failed"
        assert body == "<b>srv-9</b>  ❌\n<code>Backup Failed</code>\n\ndisk full"

    @pytest.mark.parametrize(("payload", "emoji"), [
        # Coolify server events carry `event`, not `type`: the emoji must follow it,
        # not substrings of the message.
        ({"server_name": "s", "event": "backup_failed", "message": "Backup done"}, "❌"),
        ({"server_name": "s", "event": "docker_cleanup_success",
          "message": "graceful shutdown of 2 containers"}, "✅"),
        ({"server_name": "s", "event": "docker_cleanup_failed", "message": "x"}, "❌"),
        ({"server_name": "s", "event": "high_disk_usage", "message": "Disk at 91%"}, "⚠️"),
        ({"server_name": "s", "event": "high_disk_usage", "success": False}, "⚠️"),
        ({"server_name": "s", "event": "backup_success_with_s3_warning", "success": True,
          "message": "Database backup succeeded locally, S3 upload failed"}, "⚠️"),
        ({"server_name": "s", "status": "cancelled"}, "⚠️"),
        ({"server_name": "s", "message": "download finished"}, "✅"),
        ({"server_name": "s", "message": "graceful shutdown complete"}, "ℹ️"),
    ])
    def test_emoji_uses_explicit_signals(self, payload, emoji):
        title, _ = _format_message(payload)
        assert title.startswith(f"{emoji} s: ")
