# RFC-0011: Log security events in the app

| Field | Value |
|---|---|
| Status | `implemented` |
| Author | muhkuh2005 |
| Created | 2026-12-07 |
| Updated | 2026-12-07 |
| Tracking issue | #74 |
| Depends on | RFC 0012 "Trusted proxies for the client address and a limit for failed Basic logins" (implemented first) |

> **Written for an implementing agent, not only for humans.**
> Anything you leave implicit will be invented. Name real file paths, real type
> names, real commands. Prefer a concrete example over a description of one.
> This document is the artifact that is iterated on — the code is the output.
> When the code and this document disagree, this document is wrong: fix it here first.

## 1. Context and scope

The container starts uvicorn with `--no-access-log` (`Dockerfile`, `CMD`),
because the access log wrote webhook tokens from the URL path into the log.
Since then a rejected request leaves no line in the app log at all:

| Request | Response | Logged today |
|---|---|---|
| Basic auth, wrong user or password | 401 | nothing |
| Basic auth, no `Authorization` header | 401 | nothing |
| `POST /webhook/{token}`, unknown token | 404 | nothing |
| `POST /webhook/coolify/{token}`, wrong token | 404 | nothing |
| Over the rate limit | 429 | nothing |
| Logged-in user lacks the right (admin-only route, someone else's resource) | 403 | nothing |
| Cross-site state-changing request | 403 | `app.auth` "Rejected cross-site request" |
| OAuth callback fails | redirect | some diagnostic lines in `app.routes.auth` |

The app logs these security events itself (owner decision). The access log
stays off. This RFC touches `app/auth.py`, `app/ratelimit.py`, `app/main.py`,
`app/routes/auth.py`, `app/routes/admin.py`, `app/routes/webhook.py` and one
new module. It does not change any response body, status code, rate-limit
decision or the log format.

**Order.** RFC 0012 ("Trusted proxies for the client address and a limit for
failed Basic logins") is implemented before this RFC. This RFC relies on what
it delivers: `client_ip(request)` in `app/client_address.py` (the trust model
of the client address is defined in RFC 0012), `_check_basic(request,
credentials)` taking the request, the limit for failed Basic logins, and the
eviction of idle keys in `app/ratelimit.py`.

`require_admin` refuses blocked users with 403, as `require_user` does (a
separate fix, landed in commit 728be80). This RFC logs that refusal.

## 2. Goals / Non-goals

**Goals**
- Each event in 3.2 writes exactly one line on the logger `app.security`,
  `WARNING` for failures, `INFO` for successes.
- Each line carries the event name, the client address (`client_ip()`), the
  route pattern (never the concrete path) and, for logins and denials, the
  user name. Never a token, password, header value other than those, or
  payload.
- A 429 is logged once per client and bucket per limited period, not per
  request.
- No request produces more than two `app.security` lines. Two happen only when a
  login event and a refusal fall into the same request: in proxy mode a request
  that creates or changes the user (`auth.login_success`) and is then refused
  (`authz.denied` or `auth.login_denied`); with OAuth and proxy both enabled an
  identity header from an untrusted peer (`auth.login_failure`) followed by a
  refused session user. Every other request produces at most one.

**Non-goals**
- Re-enabling the access log, an access log with masked paths.
- Rotating secrets; metrics, alerting, SIEM shipping; log retention (16.4.x).
- The `/health` probe (#69); the httpx/authlib debug-log fixes.
- Logging successful Basic-auth requests (Basic authenticates every request:
  one line per page view).
- How the client address is derived and which requests are rate-limited
  (RFC 0012).
- Changing the log format or the timestamp (`%(asctime)s` in local time; the
  image runs in UTC).
- Replacing existing diagnostic lines (`oauth callback failed for %s: %s`,
  `oauth userinfo failed ...`, the CSRF warning). They stay as they are.
  The CSRF 403 keeps its own line and gets no `authz.denied` line.

## 3. Design

### 3.1 Overview

A new module `app/security_log.py` owns the logger `app.security`, the
function `log_event`, the exception `AccessDenied`, and `for_log` (moved
unchanged from `app/auth.py:_for_log`). It imports `client_ip` from
`app/client_address.py` (RFC 0012) and nothing else from `app`. The guards,
handlers and the rate limiter call `log_event` where they already decide to
reject or accept. Authorization denials deep in `app/routes/admin.py` have no
`request` at hand; they raise `AccessDenied`, and one exception handler in
`app/main.py` logs and then answers exactly like FastAPI's default handler.

### 3.2 Interfaces

```python
# app/security_log.py
logger = logging.getLogger("app.security")

def for_log(value: str | None) -> str: ...  # body moved verbatim from auth._for_log

def log_event(level: int, event: str, request, **fields: object) -> None:
    """One line: event=<event> client_ip=<r> [route=<r>] <key>=<r> ...

    client_ip is app.client_address.client_ip(request). <r> is
    repr(for_log(str(value))). Fields whose value is None are left out. route
    is request.scope["route"].path when a route matched (FastAPI sets it before
    dependencies run), and is left out otherwise (middleware).
    """

class AccessDenied(HTTPException):  # fastapi.HTTPException
    """403 whose handler in app.main logs authz.denied first."""
    def __init__(self, detail: str, reason: str, user) -> None:
        super().__init__(status_code=403, detail=detail)
        self.reason = reason
        self.user_id = user.id
        self.user = user.email or user.name or user.provider_sub

# app/main.py
@app.exception_handler(security_log.AccessDenied)
async def _log_access_denied(request: Request, exc: security_log.AccessDenied):
    security_log.log_event(logging.WARNING, "authz.denied", request,
                           reason=exc.reason, user_id=exc.user_id, user=exc.user)
    return await fastapi.exception_handlers.http_exception_handler(request, exc)
```

`user` in `AccessDenied` is typed with a `TYPE_CHECKING`-only import of
`app.models.User`, so `security_log` does not import the models at runtime.
Starlette picks the handler by walking the exception's MRO, so this handler
wins over the default `HTTPException` handler; status, body
(`{"detail": "..."}`) and headers stay as they are today. Code and tests that
catch `HTTPException` keep working, since `AccessDenied` is one.

Formatting rule (16.4.1): the message is built as
`"event=%s" + "".join(f" {key}=%r" for key in keys)` with the values passed
as logging args, never interpolated into the format string. Keys and event
names are code constants. Every value goes through `for_log` (cut to 200
characters, CR/LF removed) and is written with `%r`, so remaining control
characters (`\t`, `\x1b`, `\x00`, U+2028) appear escaped. This is the same
`_for_log` + `%r` pattern the CSRF warning in `app/auth.py` uses.

`user` below means, for a `User` row, `u.email or u.name or u.provider_sub`;
for Basic, `credentials.username`; for a proxy failure, the value of the
`PROXY_AUTH_UID_HEADER` header as `auth._header()` returns it.

Events:

| Event | Level | Where |
|---|---|---|
| `auth.basic_failure` | WARNING | `app/auth.py:_check_basic`, both 401 branches |
| `webhook.unknown_token` | WARNING | `app/routes/webhook.py:receive_webhook` (`if not project`) and `receive_coolify_webhook` (token check), before the 404 |
| `ratelimit.exceeded` | WARNING | `app/ratelimit.py:RateLimitMiddleware.dispatch` and the failed-Basic-login limit of RFC 0012 in `_check_basic`; first denial per period only (3.5) |
| `auth.login_failure` | WARNING | `app/routes/auth.py:oauth_callback` (token exchange `except`, `if not profile.sub`); `app/auth.py:_proxy_user` (untrusted peer) |
| `auth.login_denied` | WARNING | `app/routes/auth.py:_start_session` (blocked); `app/auth.py:require_user` and `require_admin` (blocked branch) |
| `auth.login_success` | INFO | `app/routes/auth.py:_start_session` after `request.session["uid"] = user.id`; `app/auth.py:_proxy_user` after `upsert_user(...)` |
| `authz.denied` | WARNING | `app/main.py:_log_access_denied`, for every `AccessDenied` (table below) |

`authz.denied` sources (each `raise HTTPException(status_code=403, ...)`
becomes `raise AccessDenied(...)` with the same `detail`):

| Location | `detail` (unchanged) | `reason` |
|---|---|---|
| `app/auth.py:require_admin`, `if not u.is_admin` | `Admin only` | `admin_only` |
| `app/routes/admin.py:_ensure_can_edit`; reached through `_dest_for_edit` and `_bot_for_edit` (all destination filter/events/visibility/toggle/delete/test/verify routes and bot edit/update/visibility/delete routes) | `Not allowed for this resource` | `not_owner` |
| `app/routes/admin.py:destination_add`, `if not can_view(user, bot.owner_id, bot.visibility)` | `Not allowed to use this bot` | `bot_not_usable` |

These are all 403s in `app/` besides the CSRF 403 (own line, see non-goals)
and the blocked-user 403 (`auth.login_denied`). Lists filtered with
`can_view` (`_visible_bots`, the destination list in `project_edit`) refuse
nothing and log nothing. `require_admin` with Basic auth never reaches the
`is_admin` check (the Basic principal is the admin).

Example lines (fake values; `asctime` shortened):

```text
... WARNING app.security event=auth.basic_failure client_ip='203.0.113.7' route='/admin' reason='bad_credentials' user='admin'
... WARNING app.security event=auth.basic_failure client_ip='203.0.113.7' route='/admin' reason='no_credentials'
... WARNING app.security event=webhook.unknown_token client_ip='198.51.100.23' route='/webhook/{token}'
... WARNING app.security event=webhook.unknown_token client_ip='198.51.100.23' route='/webhook/coolify/{token}'
... WARNING app.security event=ratelimit.exceeded client_ip='198.51.100.23' bucket='webhook' limit='120'
... WARNING app.security event=ratelimit.exceeded client_ip='203.0.113.7' route='/admin' bucket='basic' limit='10'
... WARNING app.security event=auth.login_failure client_ip='203.0.113.7' route='/auth/{provider}/callback' provider='github' reason='callback_error'
... WARNING app.security event=auth.login_failure client_ip='203.0.113.7' route='/auth/{provider}/callback' provider='google' reason='no_subject'
... WARNING app.security event=auth.login_failure client_ip='203.0.113.9' route='/admin' provider='proxy' reason='untrusted_peer' user='alice'
... WARNING app.security event=auth.login_denied client_ip='203.0.113.7' route='/auth/{provider}/callback' provider='github' reason='blocked' user_id='4' user='mallory@example.com'
... WARNING app.security event=auth.login_denied client_ip='192.0.2.10' route='/admin/settings' provider='proxy' reason='blocked' user_id='5' user='alice'
... INFO app.security event=auth.login_success client_ip='203.0.113.7' route='/auth/{provider}/callback' provider='github' user_id='3' user='alice@example.com' status='approved'
... INFO app.security event=auth.login_success client_ip='192.0.2.10' route='/admin' provider='proxy' user_id='5' user='alice' status='pending'
... WARNING app.security event=authz.denied client_ip='192.0.2.10' route='/admin/users' reason='admin_only' user_id='6' user='bob@example.com'
... WARNING app.security event=authz.denied client_ip='192.0.2.10' route='/admin/bots/{bot_id}/delete' reason='not_owner' user_id='6' user='bob@example.com'
... WARNING app.security event=authz.denied client_ip='192.0.2.10' route='/admin/projects/{project_id}/destinations/add' reason='bot_not_usable' user_id='6' user='bob@example.com'
```

Details per call site:

- **`_check_basic(request, credentials)`** (signature from RFC 0012):
  `reason='no_credentials'` when `credentials is None` (no `user` field);
  otherwise `reason='bad_credentials'` with `user=credentials.username`.
  The first 401 branch is `credentials is None or not settings.admin_password`;
  with credentials and no admin password (Basic mode refuses to boot without
  one) it logs `bad_credentials`.
  Never the password, never which of user or password was wrong. When RFC
  0012's limit refuses the request (429; only with `RATELIMIT_ENABLED`, after
  `ratelimit.basic_login_limited(ip, now)` returned `True`), log
  `ratelimit.exceeded` `bucket='basic'` `limit=ratelimit_login_per_min`
  instead, once per period (3.5, `ratelimit.basic_first_denial(ip, now)`),
  and no `basic_failure`.
- **Webhooks**: no extra field. `route` already tells the two routes apart.
  The token, the body and headers are not logged.
- **OAuth callback**: `provider` is the path parameter, logged only after
  `auth.oauth.create_client(provider)` returned a client (registered names
  only). `reason='callback_error'` for the `authorize_access_token` exception
  (covers state mismatch and token exchange); the exception text is not part of
  the event (the existing diagnostic line keeps it). `reason='no_subject'` when
  `profile.sub` is empty. 404s for disabled OAuth or unknown providers are not
  logged (no login attempt).
- **`_start_session`**: blocked → `auth.login_denied`; otherwise after the
  session is set → `auth.login_success` with `status=user.status`
  (`approved` or `pending`). This is once per session creation.
- **`_proxy_user`**: read `sub` before the trust check; if the peer is not
  trusted *and* `sub` is set → `auth.login_failure` `provider='proxy'`
  `reason='untrusted_peer'` `user=sub`, then `return None` as today. No line
  when no identity header is present (anonymous request).
  **Decision (owner):** a proxy login success is logged only when the user
  record is created or changed, i.e. after the `upsert_user` call (new user,
  changed name or e-mail, admin promotion) → `auth.login_success`
  `provider='proxy'`. The early `return u` (nothing changed) logs nothing.
  Proxy mode has no app session; the proxy logs its own logins.
- **`require_user` and `require_admin`**, blocked branch → `auth.login_denied`
  `provider=u.provider` `reason='blocked'` `user_id` `user`, then the 403.

### 3.3 Data model and storage

One new module-level dict in `app/ratelimit.py`, next to `_hits`:
`_limited_until: dict[str, float] = {}` (key as in `_hits`, value a
`time.monotonic()` time), guarded by the same lock as `_hits` and evicted by
the same idle-key sweep (RFC 0012): an entry whose value is in the past is
dropped. When `_hits` is at `MAX_KEYS` and drops its oldest key (RFC 0012),
the `_limited_until` entry of that key goes too, so both dicts stay within
`MAX_KEYS`. No database change, no migration.

### 3.4 Affected code

| Path | Change |
|---|---|
| `app/security_log.py` | new: `logger`, `for_log`, `log_event`, `AccessDenied` |
| `app/main.py` | `_log_access_denied` exception handler |
| `app/ratelimit.py` | `_limited_until`; `first_denial`, `basic_first_denial`; log on first denial in the middleware; sweep drops past entries; `MAX_KEYS` eviction drops the evicted key's entry |
| `app/auth.py` | `_for_log` removed (CSRF warning uses `security_log.for_log`); log calls in `_check_basic`, `_proxy_user`, `require_user`, `require_admin`; `AccessDenied` in `require_admin` |
| `app/routes/auth.py` | log calls in `oauth_callback`, `_start_session` |
| `app/routes/admin.py` | `AccessDenied` in `_ensure_can_edit` and `destination_add` |
| `app/routes/webhook.py` | log calls before both `HTTPException(status_code=404, detail="unknown token")` |
| `tests/test_security_log.py` | new: the acceptance tests in 6 |
| `tests/conftest.py` | `fresh_limiter` also empties `_limited_until` |
| `tests/test_oauth_flow.py`, `tests/test_proxy_auth.py`, `tests/test_authz.py`, `tests/test_auth_accounts.py` | fake requests gain `client`, `headers`, `scope` (7) |

### 3.5 Constraints and invariants

- **Once per limited period (429).** `_hits[key]` holds only the timestamps of
  *allowed* (for Basic: *failed*) attempts; denials are not recorded. So the
  limited period of a key ends exactly when `_hits[key][0] + WINDOW` has
  passed. `_limited_until` records that the period was already logged. A
  function in `app/ratelimit.py`, called right after `_allow` (middleware) or
  `basic_login_limited` (`_check_basic`) returned a denial with the same
  `now`. Both of those return a plain `bool` and release the lock
  (`tests/test_ratelimit.py` asserts `_allow(...) is True/False`), so
  `first_denial` takes the lock itself; its check-and-set is atomic, so two
  concurrent denials never both return `True`:

  ```python
  def first_denial(key: str, now: float) -> bool:
      """True once per limited period of key."""
      with _lock:
          if now <= _limited_until.get(key, float("-inf")):
              return False
          dq = _hits.get(key)
          _limited_until[key] = dq[0] + WINDOW if dq else now + WINDOW  # limit 0: no hits
          return True


  def basic_first_denial(ip: str, now: float) -> bool:
      return first_denial(_basic_key(ip), now)
  ```

  The pruning in `app/ratelimit.py` drops entries `< now - WINDOW`, so a
  denial at `now == dq[0] + WINDOW` is still inside the period (strict
  comparison above). `log_event` is called after the lock is released.
- **Flood bound.** At most two `app.security` lines per request (see Goals). The limits
  themselves (webhook and login buckets, failed Basic logins, the client key)
  are defined by RFC 0012; once a client is limited it gets 429 and, per
  period, one `ratelimit.exceeded` line instead of per-request lines. Lines
  that no limit covers (`no_credentials`, `authz.denied`, `login_denied`, proxy
  `untrusted_peer`), and all lines when `RATELIMIT_ENABLED=false`, are bounded
  only by the one-line-per-request rule, the volume the access log had.
- No response status, body, header or redirect changes.
- The format `%(asctime)s %(levelname)s %(name)s %(message)s` is unchanged.

## 4. Alternatives considered

- **Access log with path masking** (a filter replacing `/webhook/<token>`).
  Rejected by the owner: it logs every request, and any missed path shape
  leaks a token again.
- **Rely on the reverse proxy's access log.** Rejected by the owner: the
  owner's Traefik logs 4xx, but operators of the public image may run without
  a proxy or without access logs; the app cannot know the user name or why a
  request failed.
- **Structured JSON logging.** Not requested; the whole app logs in the plain
  format above. `key=%r` pairs are greppable and parseable without changing
  every other log line.
- **Pass `request` into `_ensure_can_edit`** instead of `AccessDenied`. Needs
  `request` threaded through `_dest_for_edit`, `_bot_for_edit` and about 15
  route signatures; the exception handler is one place.

## 5. Cross-cutting concerns

**Security (OWASP ASVS 5.0, level 2: the app has authentication)**

| Requirement | Level | How | AC |
|---|---|---|---|
| 16.3.1 all authentication operations logged, success and failure, with the type of authentication | 2 | `auth.basic_failure`, `auth.login_failure`, `auth.login_denied`, `auth.login_success`, each with `provider` or the Basic event name. Successful Basic requests are not logged (owner decision; Basic has no login operation) | 1, 2, 7–12 |
| 16.3.2 failed authorization attempts logged | 2 | `authz.denied` for every 403 in 3.2, `webhook.unknown_token` (the token authorises the project), `auth.login_denied` for blocked users | 3, 4, 10, 12, 18–20 |
| 16.3.3 attempts to bypass anti-automation logged | 2 | `ratelimit.exceeded`, once per period, for the middleware buckets and the failed-Basic-login limit | 5, 6, 21 |
| 16.2.5 sensitive data logged by protection level | 2 | no token, password, cookie, `Authorization` header, payload; user name only | 1, 3, 4, 9, 13, 14 |
| 16.4.1 encoding to prevent log injection | 2 | `for_log` + `%r`, values only as logging args | 15, 16 |
| 16.2.1 when, where, who, what | 2 | `asctime`, `client_ip` + `route`, `user`, `event` | all |

Residual risk: a user who types the password into the user-name field of the
Basic prompt gets it logged as `user` (owner decision to log the attempted
name; cut to 200 characters).

**Privacy**: OAuth/proxy and `authz.denied` lines carry the e-mail address or
name of the user (personal data) at `INFO`/`WARNING`; operators who ship logs
elsewhere ship those.

**Performance/cost**: one log call per rejected request; one dict lookup per
429.

**Failure modes**: logging errors are handled by the `logging` module
(`handleError`), the request outcome does not change.

## 6. Acceptance criteria

All in `tests/test_security_log.py`. "Lines" means
`[r for r in caplog.records if r.name == "app.security"]`, captured with
`caplog.set_level(logging.DEBUG)` (root at DEBUG, so DEBUG lines of every
`app.*` logger are captured too). "No secret" means: the secret string does not
occur in `r.getMessage()` of any record whose `r.name` starts with `app`.

HTTP tests use `fastapi.testclient.TestClient(app.main.app, client=("10.0.0.2", 50000))`
with the conftest defaults (`ADMIN_USER=admin`, `ADMIN_PASSWORD=test-password`,
`COOLIFY_INCOMING_TOKEN=test-incoming-token`). The peer `10.0.0.2` is a
trusted proxy under RFC 0012's default, so `X-Forwarded-For` sets
`client_ip`. Rate-limit tests build a `Starlette` sub-app with
`RateLimitMiddleware` as `tests/test_ratelimit.py` does (the conftest
disables the middleware on the main app), clear `_hits` and `_limited_until`
with the `fresh_limiter` fixture of `tests/conftest.py`, and use a fresh
`X-Forwarded-For` address per test. A test that moves the clock replaces the
module attribute (`app.ratelimit.time`, `app.auth.time`) with a fake clock, as
`tests/test_basic_limit.py` does; it never patches `time.monotonic` itself,
which the event loop also reads. OAuth and proxy criteria
(7–12) call `oauth_callback`, `_proxy_user`, `require_user` and
`require_admin` directly with the fake requests of their test files; those
fakes carry no matched route, so their lines have no `route=` and the
criteria check the listed `key=value` parts with `in`, not the whole message.

1. **Given** Basic mode, **when** `GET /admin` with user `admin`, password
   `wrong-pass-123`, header `X-Forwarded-For: 203.0.113.7`, **then** 401 and
   exactly one line, level `WARNING`, message
   `event=auth.basic_failure client_ip='203.0.113.7' route='/admin' reason='bad_credentials' user='admin'`;
   `wrong-pass-123` is not in any `app*` record
   → `test_v5_0_0_16_3_1_basic_failure_is_logged_without_password`
2. **Given** Basic mode, **when** `GET /admin` without credentials, **then**
   401 and one `WARNING` line `event=auth.basic_failure ... route='/admin' reason='no_credentials'`
   with no `user=` → `test_v5_0_0_16_3_1_basic_missing_credentials_is_logged`
3. **Given** no project with token `tok-unknown-123`, **when**
   `POST /webhook/tok-unknown-123`, **then** 404 and one `WARNING` line
   `event=webhook.unknown_token client_ip='...' route='/webhook/{token}'`;
   `tok-unknown-123` is not in any `app*` record
   → `test_v5_0_0_16_3_2_unknown_webhook_token_is_logged_without_token`
4. **Given** `COOLIFY_INCOMING_TOKEN=test-incoming-token`, **when**
   `POST /webhook/coolify/wrong-token-456`, **then** 404 and one `WARNING` line
   with `route='/webhook/coolify/{token}'`; neither `wrong-token-456` nor
   `test-incoming-token` is in any `app*` record
   → `test_v5_0_0_16_3_2_wrong_coolify_token_is_logged_without_token`
5. **Given** `ratelimit_webhook_per_min=2`, **when** one client sends 5
   requests to `/webhook/x`, **then** requests 3–5 get 429 and there is exactly
   one `WARNING` line `event=ratelimit.exceeded client_ip='<ip>' bucket='webhook' limit='2'`
   (no `route=`); **and when** the clock passes `dq[0] + WINDOW` (fake clock
   as `app.ratelimit.time`) and the client again sends 3 requests,
   **then** one more line (2 in total); a second client over the limit gets
   its own line → `test_v5_0_0_16_3_3_rate_limit_is_logged_once_per_period`
6. **Given** `ratelimit_webhook_per_min=0`, **when** one client sends 3
   requests, **then** all 429 and one line; after 61 s (patched clock) one more
   → `test_rate_limit_zero_logs_once_per_window`
7. **Given** OAuth enabled and a fake client whose `authorize_access_token`
   raises, **when** the callback runs for `github`, **then** one `WARNING` line
   containing `event=auth.login_failure`, `provider='github'`, `reason='callback_error'`
   → `test_v5_0_0_16_3_1_oauth_callback_error_is_logged`
8. **Given** a fake client returning a profile without `sub`, **when** the
   callback runs, **then** one `WARNING` line with `reason='no_subject'`
   → `test_v5_0_0_16_3_1_oauth_without_subject_is_logged`
9. **Given** a fake client returning `sub=1`, e-mail `alice@example.com`, an
   access token `gho_secret_token_789`, **when** the callback runs, **then**
   one `INFO` line with `event=auth.login_success`, `provider='github'`,
   `user_id='<id>'`, `user='alice@example.com'`, `status='<approved|pending>'`;
   `gho_secret_token_789` is not in any `app*` record
   → `test_v5_0_0_16_3_1_oauth_success_is_logged_once`
10. **Given** an existing blocked GitHub user, **when** the callback runs for
    it, **then** one `WARNING` line with `event=auth.login_denied`,
    `reason='blocked'` and no `login_success`
    → `test_v5_0_0_16_3_1_oauth_blocked_user_is_logged`
11. **Given** proxy mode with `PROXY_AUTH_TRUSTED_PROXIES=10.0.0.0/8`, **when**
    a request from peer `203.0.113.9` carries the uid header `alice`, **then**
    `_proxy_user` returns `None` and one `WARNING` line with
    `event=auth.login_failure`, `provider='proxy'`, `reason='untrusted_peer'`, `user='alice'`;
    the same request without the header logs nothing
    → `test_v5_0_0_16_3_1_proxy_header_from_untrusted_peer_is_logged`
12. **Given** proxy mode, **when** a trusted peer sends a new uid `alice`,
    **then** one `INFO` line with `event=auth.login_success`, `provider='proxy'`,
    `user='alice'`; a second identical request logs nothing; a request with a
    changed name header logs one more `login_success`; **when** the user is
    blocked, **then** `require_user` and `require_admin` (user made admin
    first) each raise 403 and each log one `WARNING` line with
    `event=auth.login_denied`, `provider='proxy'`, `reason='blocked'`
    → `test_v5_0_0_16_3_1_proxy_login_success_on_change_and_blocked_denial`
13. **Given** each of scenarios 1, 3, 4, 9 run at DEBUG, **then** no `app*`
    record contains the password, token, `Authorization` header value or
    cookie used in it → `test_v5_0_0_16_2_5_no_secret_in_any_app_record_at_debug`
    (parametrised)
14. **Given** `POST /webhook/<unknown>` with a JSON body `{"secret": "body-secret-1"}`,
    **then** `body-secret-1` is not in any `app*` record
    → part of `test_v5_0_0_16_2_5_no_secret_in_any_app_record_at_debug`
15. **Given** Basic user `"x\r\nINFO app.security event=auth.login_success"`
    and `"evil\x1b[2J\t\u2028"`, **when** `_check_basic` rejects it, **then**
    one record whose `getMessage()` contains no `\r`, `\n`, `\x1b`, `\t`,
    U+2028, and contains the escaped form (`\\x1b`, `\\t`, `\\u2028`)
    → `test_v5_0_0_16_4_1_user_name_cannot_forge_log_lines` (call
    `_check_basic` directly; HTTP clients refuse CR/LF in headers)
16. **Given** a proxy uid header `"alice\tevent=auth.login_success"` from an
    untrusted peer, **then** the line contains `user='alice\\tevent=auth.login_success'`
    (one quoted value) and no raw tab; **given** `X-Forwarded-For:
    "203.0.113.7\x1b[31m"` on an unknown-token webhook request, **then** the
    line's `client_ip` is a quoted value without a raw `\x1b`
    → `test_v5_0_0_16_4_1_header_values_cannot_forge_log_lines`
17. `log_event` unit: `None` fields are omitted; a 500-character value is cut to
    200 before `repr`; without `scope["route"]` there is no `route=`
    → `test_log_event_format`
18. **Given** OAuth mode and an approved non-admin user `bob@example.com`
    with a session, **when** `GET /admin/users`, **then** 403
    `{"detail": "Admin only"}` (unchanged) and one `WARNING` line
    `event=authz.denied client_ip='...' route='/admin/users' reason='admin_only' user_id='<id>' user='bob@example.com'`
    → `test_v5_0_0_16_3_2_admin_only_denial_is_logged`
19. **Given** two non-admin users and a bot owned by the first, **when** the
    second posts `/admin/bots/{bot_id}/delete`, **then** 403
    `{"detail": "Not allowed for this resource"}` and one line with
    `reason='not_owner'` and `route='/admin/bots/{bot_id}/delete'`; the same
    for `/admin/destinations/{dest_id}/toggle` on someone else's destination
    → `test_v5_0_0_16_3_2_ownership_denial_is_logged`
20. **Given** a private bot of another user, **when** a non-admin posts
    `/admin/projects/{project_id}/destinations/add` with its `bot_id`,
    **then** 403 `{"detail": "Not allowed to use this bot"}` and one line with
    `reason='bot_not_usable'` → `test_v5_0_0_16_3_2_bot_use_denial_is_logged`
21. **Given** rate limiting enabled with `ratelimit_login_per_min=2`, **when**
    one client sends 5 Basic requests with a wrong password, **then** two
    `auth.basic_failure` lines, then 429s and exactly one
    `event=ratelimit.exceeded ... bucket='basic' limit='2'` line
    → `test_v5_0_0_16_3_3_basic_limit_is_logged_once_per_period`

Criteria 18–20 run through `TestClient` with an OAuth session, the way
`tests/test_authz.py` drives real route bodies, but with the real guards:
`tests/test_authz.py` replaces `require_user` by a dependency override, which
would skip the `require_admin` check criterion 18 tests. The test app is
imported in Basic mode without `SessionMiddleware`, so the `TestClient` wraps
`app.main.app` in an ASGI function that sets `scope["session"] = {"uid": <id>}`;
OAuth is switched on with `override_settings(oauth_enabled_providers=("github",))`.

Checklist for the PR that implements this RFC:

- [x] Acceptance criteria above are covered by tests
- [x] RFC 0012 is merged first

## 7. Test plan

Unit and in-process HTTP tests only (pytest + `TestClient`), no Docker. OAuth
providers are faked the way `tests/test_oauth_flow.py` does
(`_patch_client`, `_fake_request`, `_enable_oauth`); proxy mode the way
`tests/test_proxy_auth.py` does (`proxy_on`, `_req`); route-level authorization
the way `tests/test_authz.py` does. Tests that import `_for_log` use the moved
name. The fake requests `_fake_request()` in `tests/test_oauth_flow.py`,
`_req()` in `tests/test_proxy_auth.py`, `_req()` in `tests/test_authz.py` and
`_req()` in `tests/test_auth_accounts.py` gain the attributes `log_event` reads
(`headers={}` / `client=None` where missing, `scope={}`); production code does
not guard against fakes. Existing tests that expect `HTTPException` with 403
keep passing (`AccessDenied` is a subclass). Run `make lint` and `make test`
(99 % line and branch coverage gate). Not tested: the real uvicorn process
and the container log driver.

## 8. Rollout and migration

No flag, no migration. RFC 0012 is deployed first. Merging to `main` deploys
production. After the deploy (replace `$URL` with the public URL, Basic mode):

```bash
curl -s -o /dev/null -w '%{http_code}\n' -u admin:not-the-password "$URL/admin"
curl -s -o /dev/null -w '%{http_code}\n' -X POST "$URL/webhook/rfc0011-check"
curl -s -o /dev/null -w '%{http_code}\n' -X POST "$URL/webhook/coolify/rfc0011-check"
```

Expect `401`, `404`, `404`, and in the container log three `WARNING app.security`
lines: `event=auth.basic_failure ... reason='bad_credentials' user='admin'`,
`event=webhook.unknown_token ... route='/webhook/{token}'`, and the same with
`route='/webhook/coolify/{token}'`, each with `client_ip` set to the address
of the machine that ran `curl`; `rfc0011-check` and `not-the-password` must
not appear. A first visit with a fresh browser logs one `no_credentials` line
(the Basic challenge); that is expected. The 429 and `authz.denied` paths are
checked by the tests, not in production (Basic mode has no non-admin users).
Rollback: revert the implementing PR (the merge deploys the revert); nothing
persistent to undo.

## 9. Open questions

None. Decided by the owner on 2026-12-07: authorization failures are logged
(`authz.denied`); proxy login success is logged only when the user record is
created or changed; the limit for failed Basic logins and the client address
are RFC 0012's.

## 10. Changelog

| Date | Change |
|---|---|
| 2026-12-07 | Created |
| 2026-12-07 | Owner decisions: add `authz.denied`; proxy success on record change only; blocked refusal in `require_admin` logged; client address and Basic limit moved to RFC 0012, implemented first; open questions closed |
| 2026-12-07 | Implemented. Corrections from the implementation: `first_denial` takes the lock itself, plus `basic_first_denial` (3.5); the `MAX_KEYS` eviction drops `_limited_until` entries (3.3); the first 401 branch of `_check_basic` and the Basic 429 condition (3.2); `fresh_limiter`, fake clocks, the fake requests of four test files, the OAuth session for criteria 18–20 (3.4, 6, 7); raw U+2028 in criterion 15 written as text |
| 2026-12-07 | Owner decision: the goal is at most two lines per request; both lines of the two edge cases are kept. |
