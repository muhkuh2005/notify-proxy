import asyncio
import html
import logging
import re
import secrets
from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from sqlalchemy.orm import Session, selectinload

from .. import audit, security_log
from ..config import get_settings
from ..database import SessionLocal, get_db
from ..models import Destination, DestinationType, FilterMode, Project
from ..notifiers import telegram, ntfy, mattermost, slack, discord
from ..notifiers import email as email_notifier
from ..services import coolify_sync

logger = logging.getLogger(__name__)
router = APIRouter()

_ERROR_STATUSES = {"failed", "failed-with-errors", "error", "cancelled", "cancelled-by-user"}
_CANCELLED_STATUSES = {"cancelled", "cancelled-by-user"}
_SUCCESS_STATUSES = {"success", "succeeded", "finished"}
# Statuses that state an outcome on their own. Any other value (e.g. "errored",
# 500) is not trusted and the remaining signals are consulted instead.
_KNOWN_STATUSES = _ERROR_STATUSES | _SUCCESS_STATUSES | {"running", "in_progress"}
# Outcome suffix of an event name (deployment_failed, BackupFinished, ...).
_SUFFIX_STATUS = {
    "success": "success", "succeeded": "success", "finished": "success",
    "failed": "failed", "failure": "failed", "error": "failed",
    "cancelled": "cancelled", "canceled": "cancelled",
}
# Events that carry no failure suffix (or even success=true) but always need
# attention: they count as errors, so errors_only passes them and ntfy alarms.
_ALERT_EVENTS = {"high_disk_usage"}
_ALERT_SUFFIX = "warning"  # e.g. backup_success_with_s3_warning
# Last-resort heuristics, matched on whole words only ("download" is not
# "down", "failover" is not "fail"). Inflections are listed explicitly.
_FAILURE_WORDS = r"fail|fails|failed|failing|failure|failures|error|errors|errored|erroring"
_FAILURE_WORDS_RE = re.compile(rf"\b(?:{_FAILURE_WORDS})\b")
_ERROR_WORDS_RE = re.compile(
    rf"\b(?:{_FAILURE_WORDS}|critical|crash|crashed|crashes|crashing|"
    r"down|timeout|timeouts|timed[ -]out)\b"
)
_SUCCESS_WORDS_RE = re.compile(
    r"\b(?:success|successful|successfully|succeeded|(?:re)?deployed|finished)\b"
)


def _tokens(identifier: Any) -> list[str]:
    """Split an event/type identifier (snake, kebab, dotted or camelCase) into
    lower-case words, e.g. ``BackupFailed`` -> ``["backup", "failed"]``."""
    return re.split(r"[\s_.\-]+", _camel_to_words(str(identifier or "")).lower().strip())


def _event_names(payload: dict[str, Any], event_type: str = "") -> list[Any]:
    return [name for name in (payload.get("event"), event_type or payload.get("type")) if name]


def _suffix_status(names: list[Any]) -> str | None:
    """Outcome encoded in the last word of the first event name that has one."""
    for name in names:
        status = _SUFFIX_STATUS.get(_tokens(name)[-1])
        if status:
            return status
    return None


def _derive_status(payload: dict[str, Any], event_type: str = "") -> str:
    """Normalise a Coolify payload to a status word.

    Coolify deployment webhooks carry NO ``status`` and NO ``type`` field.
    They expose ``event`` ("deployment_success" / "deployment_failed") plus a
    ``success`` bool. Older/other shapes may still send ``status``/``type``, so
    fall through every known signal, then whole words in ``message``, before
    giving up with the event name or "unknown".
    """
    explicit = payload.get("status")
    if explicit:
        return str(explicit)

    event = str(payload.get("event") or event_type or "")
    suffix = _suffix_status([event])
    if suffix:
        return suffix

    success = payload.get("success")
    if isinstance(success, bool):
        return "success" if success else "failed"

    message = str(payload.get("message") or "").lower()
    if _SUCCESS_WORDS_RE.search(message):
        return "success"
    if _FAILURE_WORDS_RE.search(message):
        return "failed"

    return event or "unknown"


def _is_alert_event(payload: dict[str, Any]) -> bool:
    for name in _event_names(payload):
        tokens = _tokens(name)
        if "_".join(tokens) in _ALERT_EVENTS or tokens[-1] == _ALERT_SUFFIX:
            return True
    return False


def _error_signal(payload: dict[str, Any]) -> bool | None:
    """Error verdict from an explicit signal, or None when there is none.

    Order: alert event, a known ``status``, an outcome suffix on ``event`` or
    ``type``, the ``success`` bool. ``message`` text is never consulted here.
    """
    if _is_alert_event(payload):
        return True
    status = str(payload.get("status") or "").lower()
    if status in _KNOWN_STATUSES:
        return status in _ERROR_STATUSES
    suffix = _suffix_status(_event_names(payload))
    if suffix:
        return suffix in _ERROR_STATUSES
    success = payload.get("success")
    if isinstance(success, bool):
        return not success
    return None


def _is_error(payload: dict[str, Any]) -> bool:
    """True when the payload reports a failure or an event needing attention.

    An explicit signal (see :func:`_error_signal`) decides on its own; whole
    words in ``status``/``event``/``type``/``message`` are only the fallback.
    """
    signal = _error_signal(payload)
    if signal is not None:
        return signal
    words = [" ".join(_tokens(name)) for name in _event_names(payload)]
    text = " ".join([str(payload.get("status") or ""), *words, str(payload.get("message") or "")])
    return bool(_ERROR_WORDS_RE.search(text.lower()))


# Event categories that can be filtered. Anything unclassified ("other") is
# never dropped — a classifier gap must not silently swallow notifications.
_FILTERABLE_CATS = {"deployment", "scheduled_task", "server"}


def _classify(payload: dict[str, Any]) -> str:
    """Bucket a Coolify webhook into deployment / scheduled_task / server / other.

    Coolify's discriminator is the top-level ``event`` (deployment_success,
    task_failed, backup_success, docker_cleanup_*, high_disk_usage, ...). Fall
    back to entity fields for older/guessed payload shapes that carry no event.
    """
    event = str(payload.get("event") or payload.get("type") or "").lower()
    if event.startswith(("deployment", "status_changed")):
        return "deployment"
    if event.startswith("task"):
        return "scheduled_task"
    if event.startswith(("backup", "docker_cleanup", "high_disk", "server", "ssl", "traefik")):
        return "server"
    # No usable event field: infer from entity keys.
    if payload.get("task_uuid") or payload.get("task_name"):
        return "scheduled_task"
    if (payload.get("server_uuid") or payload.get("server_name")) and not (
            payload.get("application_uuid") or payload.get("application_name")):
        return "server"
    if payload.get("application_uuid") or payload.get("application_name") or event.startswith("deployment"):
        return "deployment"
    return "other"


def _camel_to_words(s: str) -> str:
    return re.sub(r"(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", " ", s)


_COMMIT_KEYS = ("commit_sha", "git_commit_sha", "commit", "sha", "revision", "version", "tag")

# Hex-only values at least this long are treated as commit SHAs and shortened.
_SHA_MIN_LEN = 12


def _short_commit(value: str) -> str:
    """Shorten a long hex SHA to 8 chars; leave tags/versions untouched."""
    s = str(value).strip()
    if len(s) >= _SHA_MIN_LEN and all(c in "0123456789abcdefABCDEF" for c in s):
        return s[:8]
    return s


def _extract_commit(payload: dict[str, Any]) -> str | None:
    """Pull a commit/version straight from the payload, if Coolify sent one."""
    for key in _COMMIT_KEYS:
        v = payload.get(key)
        if v and str(v).strip().lower() != "head":
            return _short_commit(v)
    return None


_NOISE_TAGS = {"latest", "main", "master", "head", "stable", "edge", ""}


async def _resolve_version(payload: dict[str, Any]) -> tuple[str, bool] | None:
    """Resolve a version marker for the notice as ``(text, is_commit)``.

    Order: commit from payload (free) -> Coolify deployment record by
    deployment_uuid (real SHA for git-push deploys) -> the deployment's docker
    image tag as a fallback "version" (webhook/API deploys store commit "HEAD").
    Noise tags like latest/main are ignored. Returns None when nothing useful.
    """
    direct = _extract_commit(payload)
    if direct:
        return direct, True
    deployment_uuid = payload.get("deployment_uuid") or ""
    if deployment_uuid:
        info = await coolify_sync.get_deployment_info(deployment_uuid)
        if info:
            if info.get("commit"):
                return _short_commit(info["commit"]), True
            tag = info.get("image_tag", "")
            if tag.lower() not in _NOISE_TAGS:
                return tag, False
    return None


def _esc(value: Any) -> str:
    """Escape a payload value for the HTML body Telegram parses (parse_mode=HTML)."""
    return html.escape(str(value), quote=False)


# Payload URLs that may become an <a href>: http(s) URLs, or a bare host
# (optionally with port and path) that starts with an ASCII letter or digit.
# Everything else (javascript:, data:, "<javascript:...>", leading spaces or
# Unicode whitespace, ...) is shown as text. Matched against the raw value.
_LINKABLE_URL = re.compile(
    r"https?://[^\s<>]+|[a-z0-9][a-z0-9.-]*(?::\d+)?(?:/[^\s<>]*)?",
    re.IGNORECASE,
)


def _link(url: Any) -> str:
    """Render a payload URL as an escaped link, or as escaped text when it is
    not a plain http(s) URL or bare host."""
    text = str(url)
    if not _LINKABLE_URL.fullmatch(text):
        return _esc(text)
    try:
        urlsplit(text)
    except ValueError:  # unparsable, e.g. "http://[::1"
        return _esc(text)
    return f'<a href="{html.escape(text, quote=True)}">{_esc(text)}</a>'


def _format_message(
    payload: dict[str, Any], version: tuple[str, bool] | None = None, fallback_name: str = "",
) -> tuple[str, str]:
    """Return (title, body) from a Coolify webhook payload.

    ``version`` is an already-resolved ``(text, is_commit)`` pair (see
    :func:`_resolve_version`); when present it is added as a body line labelled
    "Commit" or "Version".
    """
    # Keys only: payload values are third-party data (URLs may embed tokens).
    logger.debug("payload keys: %s", list(payload.keys()))

    event_type = payload.get("type", "")
    message = payload.get("message", "")

    # Server-level events (docker cleanup, backups, etc.) have server_name/server_uuid
    # but no application_name/application_uuid
    is_server_event = bool(
        payload.get("server_name") or payload.get("server_uuid")
    ) and not payload.get("application_name") and not payload.get("application_uuid")

    if is_server_event:
        server = payload.get("server_name") or payload.get("server_uuid", "server")
        url = payload.get("url", "")
        event_label = _camel_to_words(event_type) if event_type else message or "Server event"

        status = _derive_status(payload, event_type).lower()
        if _is_error(payload):
            emoji = "⚠️" if _is_alert_event(payload) or status in _CANCELLED_STATUSES else "❌"
        elif status in _SUCCESS_STATUSES:
            emoji = "✅"
        else:
            emoji = "ℹ️"

        title = f"{emoji} {server}: {event_label}"
        parts = [f"<b>{_esc(server)}</b>  {emoji}"]
        if event_label and event_label != message:
            parts.append(f"<code>{_esc(event_label)}</code>")
        if url:
            parts.append(_link(url))
        if message:
            parts.append(f"\n{_esc(message)}")
        return title, "\n".join(parts)

    # Application-level events.
    # Coolify deployment webhooks use real keys: event/success/message,
    # application_name, project, environment, deployment_url, fqdn.
    # Keep the older guessed keys as fallbacks for other event shapes.
    status = _derive_status(payload, event_type)
    app_name = payload.get("application_name") or payload.get("name") or fallback_name or "unknown app"
    app_url = (payload.get("deployment_url") or payload.get("fqdn")
               or payload.get("application_url") or payload.get("url", ""))
    project = payload.get("project") or payload.get("project_name", "")
    env = payload.get("environment") or payload.get("environment_name", "")

    status_emoji = {
        "finished": "✅",
        "success": "✅",
        "failed": "❌",
        "failed-with-errors": "❌",
        "error": "❌",
        "cancelled": "⚠️",
        "cancelled-by-user": "⚠️",
        "in_progress": "🔄",
        "running": "🔄",
    }.get(str(status).lower(), "ℹ️")

    display_name = f"{project} — {app_name}" if project else app_name
    title = f"{status_emoji} {display_name}: {status}"
    parts = [f"<b>{_esc(display_name)}</b>  {status_emoji} <code>{_esc(status)}</code>"]
    if version:
        text, is_commit = version
        parts.append(f"{'Commit' if is_commit else 'Version'}: <code>{_esc(text)}</code>")
    if env:
        parts.append(f"Env: {_esc(env)}")
    if app_url:
        parts.append(f"URL: {_link(app_url)}")
    if message:
        parts.append(f"\n{_esc(message)}")

    return title, "\n".join(parts)


async def _read_json_object(request: Request) -> dict:
    """Return the JSON body as a dict; malformed or non-object JSON yields {}."""
    try:
        payload = await request.json()
    except Exception:
        return {}
    return payload if isinstance(payload, dict) else {}


@router.post("/webhook/{token}")
async def receive_webhook(token: str, request: Request, background_tasks: BackgroundTasks,
                          db: Session = Depends(get_db, scope="function")):
    project = db.query(Project).filter(Project.token == token).first()
    if not project:
        security_log.log_event(logging.WARNING, "webhook.unknown_token", request)
        raise HTTPException(status_code=404, detail="unknown token")

    payload = await _read_json_object(request)

    logger.info("webhook project=%s payload_keys=%s", project.name, list(payload.keys()))
    background_tasks.add_task(_dispatch_in_background, project.id, payload)
    return {"project": project.name, "queued": True}


def _strip_html(text: str) -> str:
    """Convert the internal HTML body to plain text (e-mail, legacy ntfy).

    Tags are removed first; only then are entities turned back into the
    original characters, so an escaped ``&lt;b&gt;`` is shown, not stripped.
    """
    text = text.replace("<b>", "").replace("</b>", "").replace("<code>", "").replace("</code>", "")
    text = re.sub(r'<a href="[^"]*">([^<]*)</a>', r"\1", text)
    return html.unescape(re.sub(r"<[^>]+>", "", text))


def _to_markdown(text: str) -> str:
    """Convert the internal HTML body to Markdown (ntfy, Mattermost, Discord; Slack via _to_slack)."""
    text = text.replace("<b>", "**").replace("</b>", "**")
    text = text.replace("<code>", "`").replace("</code>", "`")
    text = re.sub(r'<a href="([^"]*)">([^<]*)</a>', r"[\2](\1)", text)
    return html.unescape(re.sub(r"<[^>]+>", "", text))


def _to_slack(text: str) -> str:
    """Convert the internal HTML body to Slack mrkdwn.

    Slack renders ``*bold*`` and ``<url|text>``; it shows Markdown's ``**x**``
    and ``[x](url)`` literally. Payload values in the body are already
    HTML-escaped, and ``&amp;``/``&lt;``/``&gt;`` is exactly the escaping Slack
    requires, so they stay escaped: a payload ``<!channel>``, ``<@U…>`` or
    ``<#C…>`` is shown as text, never parsed as a mention. Links become
    placeholders while the tags are converted, so the generated ``<url|text>``
    is not escaped again. Only plain http(s) URLs become links; anything else
    is sent as its (escaped) label.
    """
    links: list[str] = []

    def _slack_link(m: re.Match) -> str:
        url, label = html.unescape(m.group(1)), m.group(2)
        if re.fullmatch(r"https?://[^\s|<>]+", url, re.IGNORECASE):
            # The label is escaped already; ">" covers a body built by hand.
            links.append(f"<{html.escape(url, quote=False)}|{label.replace('>', '&gt;')}>")
        else:
            links.append(label)
        return f"\x00{len(links) - 1}\x00"

    # NUL from a payload value must not be read as a placeholder.
    text = re.sub(r'<a href="([^"]*)">([^<]*)</a>', _slack_link, text.replace("\x00", ""))
    text = text.replace("<b>", "*").replace("</b>", "*")
    text = text.replace("<code>", "`").replace("</code>", "`")
    text = re.sub(r"<[^>]+>", "", text)
    return re.sub(r"\x00(\d+)\x00", lambda m: links[int(m.group(1))], text)


class PermanentSendError(Exception):
    """A send failed for a reason that retrying can never fix (bad chat id,
    blocked bot). Raised by a factory to stop retries and disable the dest."""


# Telegram errors that mean the destination is dead, not flaky.
_TG_PERMANENT = (
    "chat not found", "bot was blocked", "user is deactivated",
    "can't initiate conversation", "chat_id is empty", "peer_id_invalid",
    "group chat was upgraded",
)


def _tg_permanent(err: str | None) -> bool:
    e = (err or "").lower()
    return any(p in e for p in _TG_PERMANENT)


def _telegram_factory(bot_token: str, chat_id: str, body: str):
    """Send factory that raises PermanentSendError on a dead-destination error
    so the dispatcher disables the dest instead of retrying it every webhook."""
    async def _send() -> bool:
        ok, err = await telegram.send_detail(bot_token, chat_id, body)
        if not ok and _tg_permanent(err):
            raise PermanentSendError(err or "telegram permanent error")
        return ok
    return _send


async def _retry_send(label: str, factory) -> bool:
    """Call an async send factory up to NOTIFY_RETRY_ATTEMPTS times with exponential
    backoff. On exhaustion, log an ERROR so dropped notifications are findable.
    PermanentSendError is never retried — it propagates to the caller."""
    attempts = get_settings().notify_retry_attempts
    for attempt in range(1, attempts + 1):
        try:
            if await factory():
                if attempt > 1:
                    logger.info("notify recovered on attempt %d/%d: %s", attempt, attempts, label)
                return True
            logger.warning("notify attempt %d/%d failed: %s", attempt, attempts, label)
        except PermanentSendError:
            raise
        except Exception as exc:
            logger.warning("notify attempt %d/%d errored (%s): %s", attempt, attempts, exc, label)
        if attempt < attempts:
            await asyncio.sleep(min(2 ** (attempt - 1), 10))
    logger.error("notify DROPPED after %d attempts: %s", attempts, label)
    return False


def _dest_target(dest) -> str:
    return (dest.telegram_chat_label or dest.telegram_chat_id or dest.ntfy_topic
            or dest.mattermost_target or dest.email_to or "-")


async def _dispatch(project: Project, payload: dict, db: Session) -> list[dict]:
    version = await _resolve_version(payload)
    title, body = _format_message(payload, version, fallback_name=project.name)
    is_err = _is_error(payload)
    category = _classify(payload)

    async def _send_dest(dest) -> dict:
        allowed = dest.event_filter if dest.event_filter is not None else (project.event_filter or "all")
        if allowed != "all" and category in _FILTERABLE_CATS and category not in allowed.split(","):
            logger.debug("project=%s dest=%s category=%s not in %s — dropped",
                         project.name, dest.id, category, allowed)
            return {"dest_id": dest.id, "type": dest.type, "ok": None, "skipped": True}
        effective = dest.filter_mode if dest.filter_mode is not None else project.filter_mode
        if effective == FilterMode.off:
            logger.debug("project=%s dest=%s filter=off — dropped", project.name, dest.id)
            return {"dest_id": dest.id, "type": dest.type, "ok": None, "skipped": True}
        if effective == FilterMode.errors_only and not is_err:
            logger.debug("project=%s dest=%s filter=errors_only — not an error, dropped", project.name, dest.id)
            return {"dest_id": dest.id, "type": dest.type, "ok": None, "skipped": True}
        bot = dest.bot
        factory = None

        if bot and dest.type == DestinationType.telegram:
            if bot.telegram_bot_token and dest.telegram_chat_id:
                factory = _telegram_factory(bot.telegram_bot_token, dest.telegram_chat_id, body)
        elif bot and dest.type == DestinationType.ntfy:
            if bot.ntfy_url and dest.ntfy_topic:
                prio = dest.ntfy_priority or (4 if is_err else 3)
                tags = ["rotating_light"] if is_err else ["white_check_mark"]
                click = (payload.get("fqdn") or payload.get("application_url")
                         or payload.get("deployment_url") or payload.get("url") or None)
                factory = lambda: ntfy.send(
                    bot.ntfy_url, dest.ntfy_topic, title, _to_markdown(body), bot.ntfy_token,
                    priority=prio, tags=tags, click=click, markdown=True,
                )
        elif bot and dest.type == DestinationType.mattermost:
            if bot.mattermost_url and bot.mattermost_token and dest.mattermost_channel_id:
                factory = lambda: mattermost.send(
                    bot.mattermost_url, bot.mattermost_token,
                    dest.mattermost_channel_id, _to_markdown(body),
                )
        elif bot and dest.type == DestinationType.slack:
            if bot.slack_url:
                factory = lambda: slack.send(bot.slack_url, _to_slack(body))
        elif bot and dest.type == DestinationType.discord:
            if bot.discord_url:
                factory = lambda: discord.send(bot.discord_url, _to_markdown(body))
        elif bot and dest.type == DestinationType.email:
            if bot.smtp_host and bot.smtp_from and dest.email_to:
                factory = lambda: email_notifier.send(
                    bot.smtp_host, bot.smtp_port, bot.smtp_user, bot.smtp_password,
                    bot.smtp_from, bot.smtp_use_tls, dest.email_to, title, _strip_html(body),
                )
        # Legacy fallback: inline credentials on destination
        elif dest.type == DestinationType.telegram and dest.telegram_bot_token and dest.telegram_chat_id:
            factory = _telegram_factory(dest.telegram_bot_token, dest.telegram_chat_id, body)
        elif dest.type == DestinationType.ntfy and dest.ntfy_url and dest.ntfy_topic:
            factory = lambda: ntfy.send(dest.ntfy_url, dest.ntfy_topic, title, _strip_html(body), dest.ntfy_token)

        if factory is None:
            logger.warning("project=%s dest=%s type=%s — no usable config, dropped",
                           project.name, dest.id, dest.type)
            return {"dest_id": dest.id, "type": dest.type, "ok": False}

        label = f"project={project.name} dest={dest.id} type={dest.type} target={_dest_target(dest)}"
        try:
            ok = await _retry_send(label, factory)
        except PermanentSendError as exc:
            logger.error("project=%s dest=%s permanently undeliverable (%s) — disabling",
                         project.name, dest.id, exc)
            return {"dest_id": dest.id, "type": dest.type, "ok": False, "disable": True}
        return {"dest_id": dest.id, "type": dest.type, "ok": ok}

    active = [dest for dest in project.destinations if dest.enabled]
    all_results = await asyncio.gather(*[_send_dest(d) for d in active], return_exceptions=True)
    results = []
    # gather preserves input order, so each result lines up with its destination.
    for dest, r in zip(active, all_results):
        if isinstance(r, BaseException):
            logger.error("project=%s dest=%s type=%s — send raised, not delivered",
                         project.name, dest.id, dest.type, exc_info=r)
            # Never expose exception details in the webhook response.
            r = {"dest_id": dest.id, "type": dest.type, "ok": False, "error": "internal"}
        results.append(r)

    dead = [dest for dest, r in zip(active, results) if r.get("disable")]
    if dead:
        db.query(Destination).filter(Destination.id.in_([dest.id for dest in dead])).update(
            {Destination.enabled: False}, synchronize_session=False)
        for dest in dead:
            audit.record(db, None, "destination.disabled", dest.id, audit.destination_name(project, dest))
        db.commit()

    return [r for r in results if not r.get("skipped")]


async def _dispatch_in_background(project_id: int, payload: dict) -> None:
    """Send a webhook's notifications after the response has gone out.

    Runs as a background task. The routes close their request session when the
    handler returns (``scope="function"``), so open a fresh one here. Project,
    destinations and bots are loaded eagerly and the connection goes back to
    the pool before the sends: a hanging provider would otherwise hold it for
    the whole retry cycle, and with the pool drained the next request blocks
    the event loop. The session takes a connection again only to disable dead
    destinations. Nothing reports a failure here any more, so log it.
    """
    db = SessionLocal()
    try:
        project = (
            db.query(Project)
            .options(selectinload(Project.destinations).selectinload(Destination.bot))
            .filter(Project.id == project_id)
            .first()
        )
        if project is None:
            logger.warning("background dispatch: project %s no longer exists — dropped", project_id)
            return
        db.close()  # release the connection; the loaded objects stay readable
        await _dispatch(project, payload, db)
    except Exception:
        logger.exception("background dispatch failed for project %s", project_id)
        try:
            db.rollback()
        except Exception:
            logger.exception("background dispatch: rollback failed for project %s", project_id)
    finally:
        db.close()


@router.post("/webhook/coolify/{token}")
async def receive_coolify_webhook(token: str, request: Request, background_tasks: BackgroundTasks,
                                  db: Session = Depends(get_db, scope="function")):
    # Require a configured incoming token. Without one, this central endpoint
    # would accept any token and act as an open relay for anyone who knows the URL.
    # Constant-time compare on bytes: str compare_digest rejects non-ASCII input.
    # surrogateescape keeps undecodable bytes from the environment comparable.
    incoming_token = get_settings().coolify_incoming_token
    if not incoming_token or not secrets.compare_digest(
            token.encode("utf-8", "surrogateescape"),
            incoming_token.encode("utf-8", "surrogateescape")):
        security_log.log_event(logging.WARNING, "webhook.unknown_token", request)
        raise HTTPException(status_code=404, detail="unknown token")

    payload = await _read_json_object(request)

    def text(*keys: str) -> str:
        """The first of `keys` that holds a string; anything else would fail as a query parameter."""
        return next((payload[k] for k in keys if isinstance(payload.get(k), str)), "")

    app_uuid = text("application_uuid")
    app_name = text("application_name", "name")
    server_uuid = text("server_uuid")
    # Payload values are the sender's: cut and repr them so they cannot forge log lines (v5.0.0-16.4.1).
    log_uuid, log_name, log_server = (security_log.for_log(v) for v in (app_uuid, app_name, server_uuid))

    # Coolify sends periodic empty pings (server_uuid only, no type/status/app fields).
    # These carry no event data and would always route to default or get dropped — skip silently.
    if (not app_uuid and not app_name and not payload.get("type")
            and not payload.get("status") and not payload.get("event")
            and payload.get("success") is None):
        logger.debug("coolify ping server_uuid=%r — empty payload, ignored", log_server)
        return {"routed": False, "reason": "empty ping"}

    logger.info("coolify webhook app_uuid=%r app_name=%r server_uuid=%r", log_uuid, log_name, log_server)

    # Route by application UUID first
    project = None
    if app_uuid:
        project = db.query(Project).filter(Project.coolify_uuid == app_uuid).first()
    # Fallback: match by app name
    if not project and app_name:
        project = db.query(Project).filter(Project.name == app_name).first()
    # Server events: route by server_uuid
    if not project and server_uuid and not app_uuid:
        project = db.query(Project).filter(Project.coolify_server_uuid == server_uuid).first()

    if not project:
        project = db.query(Project).filter(Project.is_default == True).first()  # noqa: E712
        if project:
            logger.info("coolify webhook: no match for uuid=%r name=%r — using default project %s",
                        log_uuid, log_name, project.name)
        else:
            logger.warning("coolify webhook: no project for uuid=%r name=%r, no default set — dropped", log_uuid, log_name)
            return {"routed": False, "reason": "no matching project and no default configured"}

    background_tasks.add_task(_dispatch_in_background, project.id, payload)
    return {"routed": True, "project": project.name, "queued": True}
