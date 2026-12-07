# RFC-0011: Log security events in the app

| Field | Value |
|---|---|
| Status | `draft` |
| Author | muhkuh2005 |
| Created | 2026-12-07 |
| Updated | 2026-12-07 |
| Tracking issue | #NNN |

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
| Cross-site state-changing request | 403 | `app.auth` "Rejected cross-site request" |
| OAuth callback fails | redirect | some diagnostic lines in `app.routes.auth` |

The app logs these security events itself (owner decision). The access log
stays off. This RFC touches `app/auth.py`, `app/ratelimit.py`,
`app/routes/auth.py`, `app/routes/webhook.py` and one new module. It does not
change any response, status code, rate-limit decision or the log format.

## 2. Goals / Non-goals

**Goals**
- Each event in 3.2 writes exactly one line on the logger `app.security`,
  `WARNING` for failures, `INFO` for successes.
- Each line carries the event name, the client IP (same source as the rate
  limiter), the route pattern (never the concrete path) and, for logins, the
  user name. Never a token, password, header value other than those, or
  payload.
- A 429 is logged once per IP and bucket per limited period, not per request.
- No request produces more than one `app.security` line.

**Non-goals**
- Re-enabling the access log, an access log with masked paths.
- Rotating secrets; metrics, alerting, SIEM shipping; log retention (16.4.x).
- The `/health` probe (#69); the httpx/authlib debug-log fixes.
- Logging successful Basic-auth requests (Basic authenticates every request:
  one line per page view).
- Changing which paths are rate-limited or how `client_ip()` derives the IP
  (it is moved unchanged; see 9).
- Changing the log format or the timestamp (`%(asctime)s` in local time; the
  image runs in UTC).
- Authorization failures other than the blocked-user denial in 3.2
  (403 "Admin only", `_ensure_can_edit` in `app/routes/admin.py`); see 9.
- Replacing existing diagnostic lines (`oauth callback failed for %s: %s`,
  `oauth userinfo failed ...`, the CSRF warning). They stay as they are.

## 3. Design

### 3.1 Overview

A new module `app/security_log.py` owns the logger `app.security`, one
function `log_event`, and two helpers moved there unchanged: `client_ip`
(from `app/ratelimit.py:_client_ip`) and `for_log` (from
`app/auth.py:_for_log`). The guards, handlers and the rate-limit middleware
call `log_event` at the point where they already decide to reject or accept.
Moving the helpers keeps one definition each and avoids an import cycle
(`ratelimit` imports `security_log`; `security_log` imports nothing from `app`).

### 3.2 Interfaces

```python
# app/security_log.py
logger = logging.getLogger("app.security")

def client_ip(request) -> str: ...        # body moved verbatim from ratelimit._client_ip
def for_log(value: str | None) -> str: ...  # body moved verbatim from auth._for_log

def log_event(level: int, event: str, request, **fields: object) -> None:
    """One line: event=<event> client_ip=<r> [route=<r>] <key>=<r> ...

    <r> is repr(for_log(str(value))). Fields whose value is None are left out.
    route is request.scope["route"].path when a route matched (FastAPI sets it
    before dependencies run), and is left out otherwise (middleware).
    """
```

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

Events (full example lines, fake values; `asctime` shortened):

| Event | Level | Where (call placed directly before the existing `raise`/`return`) |
|---|---|---|
| `auth.basic_failure` | WARNING | `app/auth.py:_check_basic`, both 401 branches |
| `webhook.unknown_token` | WARNING | `app/routes/webhook.py:receive_webhook` (`if not project`) and `receive_coolify_webhook` (token check) |
| `ratelimit.exceeded` | WARNING | `app/ratelimit.py:RateLimitMiddleware.dispatch`, first denial only (3.5) |
| `auth.login_failure` | WARNING | `app/routes/auth.py:oauth_callback` (token exchange `except`, `if not profile.sub`); `app/auth.py:_proxy_user` (untrusted peer) |
| `auth.login_denied` | WARNING | `app/routes/auth.py:_start_session` (blocked); `app/auth.py:require_user` (`u.status == "blocked"`) |
| `auth.login_success` | INFO | `app/routes/auth.py:_start_session` after `request.session["uid"] = user.id`; `app/auth.py:_proxy_user` after `upsert_user(...)` |

```text
... WARNING app.security event=auth.basic_failure client_ip='203.0.113.7' route='/admin' reason='bad_credentials' user='admin'
... WARNING app.security event=auth.basic_failure client_ip='203.0.113.7' route='/admin' reason='no_credentials'
... WARNING app.security event=webhook.unknown_token client_ip='198.51.100.23' route='/webhook/{token}'
... WARNING app.security event=webhook.unknown_token client_ip='198.51.100.23' route='/webhook/coolify/{token}'
... WARNING app.security event=ratelimit.exceeded client_ip='198.51.100.23' bucket='webhook' limit='120'
... WARNING app.security event=auth.login_failure client_ip='203.0.113.7' route='/auth/{provider}/callback' provider='github' reason='callback_error'
... WARNING app.security event=auth.login_failure client_ip='203.0.113.7' route='/auth/{provider}/callback' provider='google' reason='no_subject'
... WARNING app.security event=auth.login_failure client_ip='203.0.113.9' route='/admin' provider='proxy' reason='untrusted_peer' user='alice'
... WARNING app.security event=auth.login_denied client_ip='203.0.113.7' route='/auth/{provider}/callback' provider='github' reason='blocked' user_id='4' user='mallory@example.com'
... WARNING app.security event=auth.login_denied client_ip='192.0.2.10' route='/admin' provider='proxy' reason='blocked' user_id='5' user='alice'
... INFO app.security event=auth.login_success client_ip='203.0.113.7' route='/auth/{provider}/callback' provider='github' user_id='3' user='alice@example.com' status='approved'
... INFO app.security event=auth.login_success client_ip='192.0.2.10' route='/admin' provider='proxy' user_id='5' user='alice' status='pending'
```

Details per call site:

- **`_check_basic`** gets the request: `_check_basic(request, credentials)`;
  the three callers `require_login`, `require_user`, `require_admin` pass it.
  `reason='no_credentials'` when `credentials is None` (no `user` field);
  otherwise `reason='bad_credentials'` with `user=credentials.username`.
  Never the password, never which of user or password was wrong.
- **Webhooks**: no extra field. `route` already tells the two routes apart.
  The token, the body and headers are not logged.
- **OAuth callback**: `provider` is the path parameter, logged only after
  `auth.oauth.create_client(provider)` returned a client (registered names
  only). `reason='callback_error'` for the `authorize_access_token` exception
  (covers state mismatch and token exchange); the exception text is not part of
  the event (the existing diagnostic line keeps it). `reason='no_subject'` when
  `profile.sub` is empty. 404s for disabled OAuth or unknown providers are not
  logged (no login attempt; bounded by the `login` bucket).
- **`_start_session`**: blocked → `auth.login_denied`; otherwise after the
  session is set → `auth.login_success` with `status=user.status`
  (`approved` or `pending`). This is once per session creation.
- **`_proxy_user`**: read `sub` before the trust check; if the peer is not
  trusted *and* `sub` is set → `auth.login_failure` `provider='proxy'`
  `reason='untrusted_peer'` `user=sub`, then `return None` as today. No line
  when no identity header is present (anonymous request). After the
  `upsert_user` call (new user, changed name/email, admin promotion) →
  `auth.login_success` `provider='proxy'`. The early `return u` (nothing
  changed) logs nothing. Proxy mode has no app session, so this is the closest
  to "once per session creation" the app can see; see 9.
- **`require_user`**, blocked branch → `auth.login_denied`
  `provider=u.provider` `reason='blocked'`, then the existing 403.

### 3.3 Data model and storage

One new module-level dict in `app/ratelimit.py`, next to `_hits`:
`_limited_until: dict[str, float] = {}` (key as in `_hits`, value a
`time.monotonic()` time). In memory, per process, lost on restart like `_hits`.
No database change, no migration.

### 3.4 Affected code

| Path | Change |
|---|---|
| `app/security_log.py` | new: `logger`, `client_ip`, `for_log`, `log_event` |
| `app/ratelimit.py` | `_client_ip` removed (moved), import `client_ip`, `log_event`; `_limited_until`; log on first denial |
| `app/auth.py` | `_for_log` removed (moved; CSRF warning uses `for_log`); `_check_basic(request, credentials)` + its 3 callers; `_proxy_user`, `require_user` log calls |
| `app/routes/auth.py` | log calls in `oauth_callback`, `_start_session` |
| `app/routes/webhook.py` | log calls before both `HTTPException(status_code=404, detail="unknown token")` |
| `tests/test_ratelimit.py` | import `client_ip` from `app.security_log` |
| `tests/test_security_log.py` | new: the acceptance tests in 6 |

### 3.5 Constraints and invariants

- **Once per limited period (429).** `_hits[key]` holds only the timestamps of
  *allowed* requests; denials are not recorded. So the limited period of a key
  ends exactly when `_hits[key][0] + WINDOW` has passed (the next request is
  then allowed). The limiter does not hold whether that period was already
  logged; `_limited_until` adds that one fact:

  ```python
  key, now = f"{bucket}:{client_ip(request)}", time.monotonic()
  if not _allow(key, limit, now):
      if now > _limited_until.get(key, float("-inf")):
          dq = _hits[key]
          _limited_until[key] = dq[0] + WINDOW if dq else now + WINDOW  # limit == 0: empty deque
          log_event(logging.WARNING, "ratelimit.exceeded", request, bucket=bucket, limit=limit)
      return JSONResponse({"detail": "rate limit exceeded"}, status_code=429)
  ```

  `_allow` pops while `dq[0] < now - WINDOW`, so a denial at
  `now == dq[0] + WINDOW` is still inside the period (strict `>` above).
  No `await` between check and update, so no race on the event loop.
  `_limited_until` grows with the same keys as `_hits` (same ceiling).
- **Flood bound.** At most one `app.security` line per request. With the
  limiter on (default), `/webhook/*` 404s are bounded by
  `RATELIMIT_WEBHOOK_PER_MIN` (120) and OAuth failures by
  `RATELIMIT_LOGIN_PER_MIN` (10) per IP and minute. Basic 401s and proxy
  failures happen on `/admin*` and `/pending`, which are in no limiter bucket:
  they are bounded only by request volume, one line per request, the volume
  the access log had. With `RATELIMIT_ENABLED=false` the middleware is not
  installed, no 429 exists, and every event is bounded only by that rule.
- No response, status code, header or redirect changes.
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

## 5. Cross-cutting concerns

**Security (OWASP ASVS 5.0, level 2: the app has authentication)**

| Requirement | Level | How | AC |
|---|---|---|---|
| 16.3.1 all authentication operations logged, success and failure, with the type of authentication | 2 | `auth.basic_failure`, `auth.login_failure`, `auth.login_denied`, `auth.login_success`, each with `provider` or the Basic event name. Successful Basic requests are not logged (owner decision; Basic has no login operation) | 1, 2, 7–12 |
| 16.3.2 failed authorization attempts logged | 2 | unknown webhook token (the token authorises the project), blocked user. Partial: see 9 | 3, 4, 10, 12 |
| 16.3.3 attempts to bypass anti-automation logged | 2 | `ratelimit.exceeded`, once per period | 5, 6 |
| 16.2.5 sensitive data logged by protection level | 2 | no token, password, cookie, `Authorization` header, payload; user name only | 1, 3, 4, 9, 13, 14 |
| 16.4.1 encoding to prevent log injection | 2 | `for_log` + `%r`, values only as logging args | 15, 16 |
| 16.2.1 when, where, who, what | 2 | `asctime`, `client_ip` + `route`, `user`, `event` | all |

Residual risks: a user who types the password into the user-name field of the
Basic prompt gets it logged as `user` (owner decision to log the attempted
name; cut to 200 characters). `client_ip` is what `client_ip()` returns,
moved unchanged; its trust model is out of scope here.

**Privacy**: OAuth/proxy lines carry the e-mail address or name of the user
(personal data) at `INFO`/`WARNING`; operators who ship logs elsewhere ship
those.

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
HTTP tests use `fastapi.testclient.TestClient(app.main.app)` with the conftest
defaults (`ADMIN_USER=admin`, `ADMIN_PASSWORD=test-password`,
`COOLIFY_INCOMING_TOKEN=test-incoming-token`). Rate-limit tests build a
`Starlette` sub-app with `RateLimitMiddleware` as `tests/test_ratelimit.py`
does (the conftest disables the middleware on the main app), clear `_hits`
and `_limited_until`, and use a fresh `X-Forwarded-For` per test. OAuth and
proxy criteria (7–12) call `oauth_callback`, `_proxy_user` and `require_user`
directly with the existing fake requests, as their test files do today; those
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
5. **Given** `ratelimit_webhook_per_min=2`, **when** one IP sends 5 requests
   to `/webhook/x`, **then** requests 3–5 get 429 and there is exactly one
   `WARNING` line `event=ratelimit.exceeded client_ip='<ip>' bucket='webhook' limit='2'`
   (no `route=`); **and when** the clock passes `dq[0] + WINDOW` (patch
   `app.ratelimit.time.monotonic`) and the IP again sends 3 requests, **then**
   one more line (2 in total); a second IP over the limit gets its own line
   → `test_v5_0_0_16_3_3_rate_limit_is_logged_once_per_period`
6. **Given** `ratelimit_webhook_per_min=0`, **when** one IP sends 3 requests,
   **then** all 429 and one line; after 61 s (patched clock) one more
   → `test_rate_limit_zero_logs_once_per_window`
7. **Given** OAuth enabled and a fake client whose `authorize_access_token`
   raises, **when** `GET /auth/github/callback`, **then** one `WARNING` line
   `event=auth.login_failure ... route='/auth/{provider}/callback' provider='github' reason='callback_error'`
   → `test_v5_0_0_16_3_1_oauth_callback_error_is_logged`
8. **Given** a fake client returning a profile without `sub`, **when** the
   callback runs, **then** one `WARNING` line `... reason='no_subject'`
   → `test_v5_0_0_16_3_1_oauth_without_subject_is_logged`
9. **Given** a fake client returning `sub=1`, e-mail `alice@example.com`, an
   access token `gho_secret_token_789`, **when** the callback runs, **then**
   one `INFO` line `event=auth.login_success ... provider='github' user_id='<id>' user='alice@example.com' status='<approved|pending>'`;
   `gho_secret_token_789` is not in any `app*` record
   → `test_v5_0_0_16_3_1_oauth_success_is_logged_once`
10. **Given** an existing blocked GitHub user, **when** the callback runs for
    it, **then** one `WARNING` line `event=auth.login_denied ... reason='blocked'` and no
    `login_success` → `test_v5_0_0_16_3_1_oauth_blocked_user_is_logged`
11. **Given** proxy mode with `PROXY_AUTH_TRUSTED_PROXIES=10.0.0.0/8`, **when**
    a request from peer `203.0.113.9` carries the uid header `alice`, **then**
    `_proxy_user` returns `None` and one `WARNING` line
    `event=auth.login_failure ... provider='proxy' reason='untrusted_peer' user='alice'`;
    the same request without the header logs nothing
    → `test_v5_0_0_16_3_1_proxy_header_from_untrusted_peer_is_logged`
12. **Given** proxy mode, **when** a trusted peer sends a new uid `alice`,
    **then** one `INFO` line `event=auth.login_success ... provider='proxy' ... user='alice'`;
    a second identical request logs nothing; **when** the user is blocked and
    `require_user` runs, **then** one `WARNING` line `event=auth.login_denied ... provider='proxy' reason='blocked'`
    → `test_v5_0_0_16_3_1_proxy_login_success_once_and_blocked_denial`
13. **Given** any scenario of 1–12 run at DEBUG, **then** no `app*` record
    contains the password, token, `Authorization` header value or cookie used
    in that scenario → covered by the "not in any record" checks above plus
    `test_v5_0_0_16_2_5_no_secret_in_any_app_record_at_debug` (parametrised
    over scenarios 1, 3, 4, 9)
14. **Given** `POST /webhook/<unknown>` with a JSON body `{"secret": "body-secret-1"}`,
    **then** `body-secret-1` is not in any `app*` record
    → part of `test_v5_0_0_16_2_5_no_secret_in_any_app_record_at_debug`
15. **Given** Basic user `"x\r\nINFO app.security event=auth.login_success"`
    and `"evil\x1b[2J\t "`, **when** `_check_basic` rejects it, **then**
    one record whose `getMessage()` contains no `\r`, `\n`, `\x1b`, `\t`,
    ` `, and contains the escaped form (`\\x1b`, `\\t`, `\\u2028`)
    → `test_v5_0_0_16_4_1_user_name_cannot_forge_log_lines` (call
    `_check_basic` directly; HTTP clients refuse CR/LF in headers)
16. **Given** `X-Forwarded-For: "203.0.113.7\x1b[31m event=forged"` on a
    request with an unknown webhook token, **then** the line contains
    `client_ip='203.0.113.7\\x1b[31m event=forged'` (one quoted value), no raw
    `\x1b`, and `event=` occurs once outside quotes; the same for a proxy uid
    header with a tab → `test_v5_0_0_16_4_1_ip_and_header_values_cannot_forge_log_lines`
17. `log_event` unit: `None` fields are omitted; a 500-character value is cut to
    200 before `repr`; without `scope["route"]` there is no `route=`
    → `test_log_event_format`

Checklist for the PR that implements this RFC:

- [ ] Acceptance criteria above are covered by tests

## 7. Test plan

Unit and in-process HTTP tests only (pytest + `TestClient`), no Docker. OAuth
providers are faked the way `tests/test_oauth_flow.py` does
(`_patch_client`, `_fake_request`, `_enable_oauth`); proxy mode the way
`tests/test_proxy_auth.py` does (`proxy_on`, `_req`). Existing tests that
assert `_client_ip` or `_for_log` are updated to the moved names. The fake
requests `_fake_request()` in `tests/test_oauth_flow.py` and `_req()` in
`tests/test_proxy_auth.py` gain the attributes `log_event` reads
(`headers={}` / `client=None` where missing, `scope={}`); production code does
not guard against fakes.
Run `make lint` and `make test` (99 % line and branch coverage gate). Not
tested: the real uvicorn process and the container log driver.

## 8. Rollout and migration

No flag, no migration. Merging to `main` deploys production. After the deploy
(replace `$URL` with the public URL, Basic mode):

```bash
curl -s -o /dev/null -w '%{http_code}\n' -u admin:not-the-password "$URL/admin"
curl -s -o /dev/null -w '%{http_code}\n' -X POST "$URL/webhook/rfc0011-check"
curl -s -o /dev/null -w '%{http_code}\n' -X POST "$URL/webhook/coolify/rfc0011-check"
```

Expect `401`, `404`, `404`, and in the container log three `WARNING app.security`
lines: `event=auth.basic_failure ... reason='bad_credentials' user='admin'`,
`event=webhook.unknown_token ... route='/webhook/{token}'`, and the same with
`route='/webhook/coolify/{token}'`; `rfc0011-check` and `not-the-password` must
not appear. A first visit with a fresh browser logs one `no_credentials` line
(the Basic challenge); that is expected. The 429 path is checked by the tests,
not in production. Rollback: revert the implementing PR (the merge deploys
the revert); nothing persistent to undo.

## 9. Open questions

1. **Proxy login success.** Proxy mode has no app session; the RFC logs
   success only when `_proxy_user` writes the user (first login, changed
   name/e-mail, promotion), not on every new proxy session. The proxy itself
   logs its logins. Accept, or track sessions in memory? Owner.
2. **401 / proxy-failure volume.** `/admin*` is in no limiter bucket, so these
   lines are bounded only by request volume (also when
   `RATELIMIT_ENABLED=false`). Accept, or count failed Basic attempts in the
   `login` bucket (a behaviour change, own RFC)? Owner.
3. **16.3.2 coverage.** 403 "Admin only" (`require_admin`), 403 "Not allowed
   for this resource" (`_ensure_can_edit`) and the other ownership denials in
   `app/routes/admin.py` are not logged. Add an `authz.denied` event here or in
   a follow-up? Owner.
4. **`client_ip` trust model.** The field is only as reliable as
   `client_ip()`; reviewing how it treats `X-Forwarded-For` is tracked
   separately. Owner.

## 10. Changelog

| Date | Change |
|---|---|
| 2026-12-07 | Created |
