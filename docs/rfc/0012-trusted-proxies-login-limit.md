# RFC-0012: Trusted proxies for the client address and a limit for failed Basic logins

| Field | Value |
|---|---|
| Status | `implemented` |
| Author | muhkuh2005 |
| Created | 2026-12-07 |
| Updated | 2026-12-07 |
| Tracking issue | #NNN (created when the branch is pushed with the implementation) |

> **Written for an implementing agent, not only for humans.**
> Anything you leave implicit will be invented. Name real file paths, real type
> names, real commands. Prefer a concrete example over a description of one.
> This document is the artifact that is iterated on — the code is the output.
> When the code and this document disagree, this document is wrong: fix it here first.

> **Handling.** This document describes a weakness that is not fixed yet in a
> public repo. It stays on the local branch `feat/trusted-proxies-login-limit`
> and is pushed together with the implementation in one PR, without a GitHub
> security advisory (owner decision, 2026-12-07; see 8 and 9).

## 1. Context and scope

`app/ratelimit.py` keys every limit by `_client_ip(request)`:

```python
def _client_ip(request) -> str:
    xff = request.headers.get("x-forwarded-for")
    if xff:
        return xff.split(",")[0].strip()
    return request.client.host if request.client else "unknown"
```

Three problems follow, all in the code on `main` at 728be80:

1. **The key is chosen by the client.** The left-most `X-Forwarded-For` entry
   is taken from any peer, not only from a reverse proxy, and is not checked
   to be an IP address (`tests/test_ratelimit.py` itself sends
   `client-<hex>`). A client that is not behind a proxy which replaces the
   header, or that reaches the app directly, sends a new value per request and
   gets a fresh bucket each time: the login (10/min) and webhook (120/min)
   limits do not hold. The same value is the client address RFC 0011 logs.
2. **The per-key state never shrinks.** `_hits` is a `defaultdict(deque)`
   whose keys are never removed. With (1), every request can add a key.
3. **Failed Basic logins are not limited.** The middleware limits only
   `/login`, `/auth/*` and `/webhook/*`. Basic auth runs in
   `app/auth.py:_check_basic` on `/admin*` and `/pending`, which are in no
   bucket. Password guessing is bounded only by the strength of
   `ADMIN_PASSWORD` (ASVS 6.3.1, level 1).

Related mechanisms that exist today:

- uvicorn's own proxy-header handling (`ProxyHeadersMiddleware`, on by
  default) rewrites `request.client` from `X-Forwarded-For` and the scheme
  from `X-Forwarded-Proto` for peers in `FORWARDED_ALLOW_IPS` (default
  `127.0.0.1,::1`). In Docker the peer is the reverse proxy, not localhost, so
  it does nothing today. `README.md` (section "Authentik as an authenticating
  proxy", the `FORWARDED_ALLOW_IPS` bullet) tells operators to leave it at the
  default, because proxy login (`app/auth.py:_from_trusted_proxy`) needs the
  real peer address in `request.client`.
- `PROXY_AUTH_TRUSTED_PROXIES` (`app/config.py`) lists the peers that may
  assert a user identity in proxy-login mode.

The owner's deployment: Coolify, Traefik in front on the Docker network
`coolify`. Traefik does not pass client-sent forwarded headers through; it
sends `X-Forwarded-For: <client address>`. The app sees Traefik's container
address (a private address) as peer.

This RFC touches `app/ratelimit.py`, `app/auth.py`, `app/config.py`, one new
module, `Dockerfile`, `Makefile`, `docker-compose.yaml`, `.env.example`,
`README.md`. RFC 0011 (security event logging) builds on it and is
implemented after it.

## 2. Goals / Non-goals

**Goals**
- `X-Forwarded-For` counts only when the direct peer is a configured trusted
  proxy; the address used is the right-most entry that is not a trusted proxy;
  every entry is validated as an IP address; otherwise the peer address is
  used.
- Exactly one mechanism derives the client address: the app's. uvicorn's
  proxy-header rewrite is switched off.
- Default behaviour keeps per-client rate limiting working behind one reverse
  proxy on a private (Docker) network without any new setting.
- The limiter's per-key state is bounded: idle keys are evicted, and the
  number of keys has a hard cap.
- At most `RATELIMIT_LOGIN_PER_MIN` failed Basic logins per client and minute;
  further attempts get 429 before the credentials are checked. Successful
  Basic requests are never counted or throttled by it.

**Non-goals**
- Logging (RFC 0011 adds `ratelimit.exceeded` for the new limit).
- Account lockout or per-user-name limits (Basic has one user; see 5).
- Limits on `/admin*` for requests with correct credentials, OAuth or proxy
  sessions.
- A shared or persistent limiter store (Redis, database); the limiter stays
  per process, as documented in `app/ratelimit.py`.
- `RFC 7239 Forwarded` header, `X-Real-IP`, `X-Forwarded-Proto`/`Host`.
- Changing `PROXY_AUTH_TRUSTED_PROXIES` or how proxy login checks its peer.

## 3. Design

### 3.1 Overview

```mermaid
flowchart LR
  C[client] --> T[reverse proxy] -->|peer = proxy address, X-Forwarded-For| A[uvicorn --no-proxy-headers]
  A --> M[RateLimitMiddleware] --> G[_check_basic]
  M -. client_ip .-> K[app/client_address.py]
  G -. client_ip .-> K
  K -. TRUSTED_PROXIES .-> S[Settings]
```

- New `app/client_address.py:client_ip(request)` replaces
  `ratelimit._client_ip`. It reads `request.client.host` (always the TCP peer,
  because uvicorn's rewrite is off) and `X-Forwarded-For`, using the new
  setting `TRUSTED_PROXIES`.
- `app/ratelimit.py` keys by `rate_key(client_ip(request))` (IPv6 by /64),
  guards its state with a lock, sweeps idle keys and caps the key count.
- `app/auth.py:_check_basic(request, credentials)` refuses with 429 while the
  client has `RATELIMIT_LOGIN_PER_MIN` failed Basic logins in the last 60 s,
  and records each failure.

### 3.2 Interfaces

**Setting `TRUSTED_PROXIES`** (new; `app/config.py`, `Settings.trusted_proxies: str`)

| Value | Meaning |
|---|---|
| unset or empty | default: `127.0.0.0/8,::1/128,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,fc00::/7` |
| comma list of addresses/networks | only these peers' `X-Forwarded-For` counts, e.g. `10.0.1.0/24` |
| `none` | no peer is trusted; `X-Forwarded-For` is never read (case and surrounding blanks ignored) |

Empty counts as unset because `docker-compose.yaml` passes every setting as
`${NAME:-}`. An invalid entry refuses boot in `Settings.validate`
(`TRUSTED_PROXIES: invalid address or network '...'`), like
`PROXY_AUTH_TRUSTED_PROXIES` today; `parse_trusted_proxies(raw, name)` gets
the variable name as a parameter for that message. New cached property
`Settings.trusted_proxy_networks -> tuple[IPNetwork, ...]` (empty for `none`,
and for a value with no entries such as `" , "`; raises the `ValueError` itself,
which `validate` triggers at boot).

Why a separate setting and not `PROXY_AUTH_TRUSTED_PROXIES`: that list grants
the right to assert any user identity, admin included; this one only decides
whose address report is believed. Sharing it would force operators to give the
reverse proxy identity powers to get correct rate limiting, and
`PROXY_AUTH_TRUSTED_PROXIES` is only parsed when proxy login is on. In a
forward-auth setup both name the same proxy; that is one extra line.

Why the private ranges as default: every existing deployment behind a reverse
proxy on a Docker network (the owner's, and the documented Coolify setup)
keeps per-client limits with no change. An empty default would key every
client by the proxy address: one client's failed logins would lock out all
others. The default still closes problem 1 for any peer with a public address
(direct exposure). Its ceiling: a peer with a private address (another
container on a shared Docker network, a LAN host when the port is published)
can still choose its key; operators who want that closed set the proxy's exact
address or subnet. Owner decision, see 9.1.

**`app/client_address.py`** (new; imports only `ipaddress`, `logging`, `app.config`)

```python
logger = logging.getLogger(__name__)
_warned: set[str] = set()  # one-time warnings per process

def client_ip(request) -> str:
    """Client address for rate limiting and logs (ASVS v5.0.0-4.1.3).

    The TCP peer, unless the peer is in TRUSTED_PROXIES and sends
    X-Forwarded-For: then the right-most entry that is not a trusted proxy,
    or the left-most entry when all are trusted. Any entry that is not an IP
    address makes the whole header count as absent (peer address).
    """
```

Algorithm, exactly:

1. `peer = request.client.host` if `request.client` else return `"unknown"`.
   Parse it with `ipaddress.ip_address`; if that fails (e.g. Starlette's
   `TestClient` default `"testclient"`), return the raw `peer` string.
   Normalise IPv4-mapped IPv6 (`::ffff:203.0.113.7` → `203.0.113.7`).
2. If `request.headers.get("x-forwarded-for")` is empty: return the peer.
3. If the peer is in no `trusted_proxy_networks`: warn once per process
   (`"Ignoring X-Forwarded-For from %s: not in TRUSTED_PROXIES"`, the peer
   address only), return the peer.
4. `entries = [e.strip() for v in request.headers.getlist("x-forwarded-for") for e in v.split(",")]`
   (all header lines, in order; RFC 9110 5.3).
5. Every entry must parse as an IP address (normalised as in 1; no ports, no
   brackets, no empty entries), including entries left of the result; this is
   checked before the walk. If one does not: warn once per process (`"X-Forwarded-For from a trusted proxy holds an
   entry that is not an IP address; using the proxy address"`, no header value)
   and return the peer. Then walk `entries` from right to left: the first
   entry that is not in a trusted network is the result. If every entry is
   trusted, the result is the left-most entry.
6. Return `str(address)`.

**`app/ratelimit.py`** (changed)

```python
WINDOW = 60.0
MAX_KEYS = 10_000                    # ponytail: fixed cap, a setting if anyone hits it
_hits: dict[str, deque] = {}         # was defaultdict(deque)
_lock = threading.Lock()             # _check_basic runs in FastAPI's threadpool
_next_sweep = 0.0

def rate_key(ip: str) -> str:
    """ip for IPv4 (and non-IP strings); the /64 network for IPv6."""

def _hits_for(key: str, now: float, create: bool) -> deque | None:
    """Under _lock: sweep if due, prune entries older than WINDOW, return the
    deque (created when create=True; when _hits is at MAX_KEYS the oldest
    inserted key is dropped first)."""

def _sweep(now: float) -> None:
    """Under _lock, at most once per WINDOW: delete keys whose deque is empty
    or whose newest entry is older than now - WINDOW."""

def _allow(key: str, limit: int, now: float) -> bool: ...   # same contract, now locked

def basic_login_limited(ip: str, now: float) -> bool:
    """True when key "basic:<rate_key(ip)>" has >= ratelimit_login_per_min
    failures in the last WINDOW. Does not create a key."""

def record_basic_failure(ip: str, now: float) -> None:
    """Append now to "basic:<rate_key(ip)>"."""
```

`RateLimitMiddleware.dispatch` keys by `f"{bucket}:{rate_key(client_ip(request))}"`;
buckets, paths and the 429 body (`{"detail": "rate limit exceeded"}`) stay
as they are. `_client_ip` is deleted.

**`app/auth.py:_check_basic(request, credentials)`** (signature changed; the
three callers `require_login`, `require_user`, `require_admin` pass
`request`)

```python
if credentials is None or not settings.admin_password:
    raise unauthorized                                   # not an attempt: not counted
if ratelimit.enabled():
    ip, now = client_ip(request), time.monotonic()
    if ratelimit.basic_login_limited(ip, now):
        raise HTTPException(status_code=429, detail="rate limit exceeded")  # before the compare
ok_user = ...; ok_pass = ...                             # unchanged, constant time
if not (ok_user and ok_pass):
    if ratelimit.enabled():
        ratelimit.record_basic_failure(ip, now)
    raise unauthorized
return _basic_admin()
```

The 429 carries no `WWW-Authenticate` header (the browser shows the JSON body
instead of a new prompt) and is decided before the credentials are compared,
so a limited client learns nothing about a guess. Correct credentials from a
client that is not limited are never counted.

Limit and window: `RATELIMIT_LOGIN_PER_MIN` (default 10) failures per
`rate_key` in a sliding 60 s window, the same window as the middleware.
Reusing the login setting: it already means "login attempts per client and
minute" for OAuth; one knob for one concept; 10 failures a minute is far above
what a person mistypes and far below guessing speed. `RATELIMIT_ENABLED=false`
switches it off together with the middleware.

**uvicorn**: `Dockerfile` `CMD` and the `Makefile` `dev` target add
`--no-proxy-headers`. `request.client` is then always the TCP peer,
`FORWARDED_ALLOW_IPS` has no effect, and `X-Forwarded-Proto` no longer sets
the scheme. Nothing depends on that scheme: OAuth redirect URIs and the
session cookie's `https_only` come from `BASE_URL`, which OAuth mode
requires, and in Docker the rewrite never applied (peer is not localhost).
The one reader of the request scheme, the webhook URLs the Projects page
shows, therefore keeps showing `http://` behind the Coolify proxy, as
`docs/deployment.md` (step 6) already says; its wording now names the flag.

### 3.3 Data model and storage

In memory, per process, lost on restart, as before. Keys: `login:<k>`,
`webhook:<k>`, `basic:<k>`, `k = rate_key(client_ip)`. Worst case
`MAX_KEYS` deques of at most `max(limits)` floats each. Measured in the image
(Python 3.15, 10 000 keys × 120 entries through `_allow`): about 55 MiB RSS on
top of the idle app (about 50 MiB), so about 110 MiB in total, inside the
container's `mem_limit: 256m`. Each entry is a float object (24 bytes) plus its
deque slot, not 8 bytes. RFC 0011's `_limited_until` follows the same keys and is
swept with them.

### 3.4 Affected code

| Path | Change |
|---|---|
| `app/client_address.py` | new: `client_ip` |
| `app/config.py` | `DEFAULT_TRUSTED_PROXIES`, `Settings.trusted_proxies`, `trusted_proxy_networks`, `parse_trusted_proxies(raw, name)`, validation in `validate` |
| `app/ratelimit.py` | `_client_ip` removed; `rate_key`, lock, sweep, cap, `basic_login_limited`, `record_basic_failure` |
| `app/auth.py` | `_check_basic(request, credentials)` with the limit; 3 callers |
| `Dockerfile`, `Makefile` | `--no-proxy-headers` |
| `docker-compose.yaml` | `TRUSTED_PROXIES: ${TRUSTED_PROXIES:-}` (`tests/test_compose_env.py` requires every setting) |
| `.env.example`, `README.md` | `TRUSTED_PROXIES` row and example; replace the `FORWARDED_ALLOW_IPS` bullet; new "Rate limiting" section (6.1.1): buckets, keys, Basic limit, lockout scope, settings |
| `docs/deployment.md` | step 6: the `http://` webhook URL is now explained by `--no-proxy-headers` |
| `tests/test_client_address.py` | new: AC 1–7, 9 |
| `tests/test_config.py` | AC 8 (`test_trusted_proxies_setting_parsing`), default and parse rows |
| `tests/test_proxy_auth.py` | `parse_trusted_proxies` calls pass the variable name |
| `tests/conftest.py` | fixture `fresh_limiter`: empty `_hits`, `_next_sweep = 0.0` |
| `tests/test_ratelimit.py` | AC 10–13; existing tests use `TestClient(..., client=("10.0.0.2", 50000))` so their `X-Forwarded-For` still counts; `test_client_ip_prefers_forwarded_for` moves to `test_client_address.py` |
| `tests/test_basic_limit.py` (new) | AC 14–17 |

### 3.5 Constraints and invariants

- `request.client` is the TCP peer everywhere (proxy login depends on it).
- A peer outside `TRUSTED_PROXIES` can never change the key or the logged
  address by any header.
- `client_ip` returns either a normalised IP address string, the raw peer
  string when the peer is not an IP, or `"unknown"`.
- No `await` while `_lock` is held; no logging while it is held.
- Responses other than the new Basic 429 are unchanged.

## 4. Alternatives considered

- **uvicorn's `FORWARDED_ALLOW_IPS` instead of an app setting.** It rewrites
  `request.client`, so proxy login would see the end user instead of the
  proxy and fail (the README warns about exactly this); its trusted list is
  outside the app's settings and validation; it is not active under
  `TestClient`. Rejected; switched off so the two cannot disagree.
- **Reuse `PROXY_AUTH_TRUSTED_PROXIES`.** Couples identity trust to address
  trust (3.2). Rejected.
- **Empty default (trust no proxy).** Safest, but silently turns every
  limit into a global one for every deployment behind a proxy until the
  operator acts; one attacker would lock all users out of login. Rejected in
  favour of the private-range default plus the one-time warning (owner
  decision, 9.1).
- **Left-most entry from trusted peers only.** The left-most entry is the one
  the client wrote; behind a proxy that appends instead of replacing, the
  client still chooses it. Rejected for right-most untrusted.
- **Limit Basic by request count in the middleware** (put `/admin*` in the
  `login` bucket). Throttles every page view of a logged-in admin (Basic sends
  credentials on every request). Rejected: count only failures.
- **Per-user-name lockout.** One Basic user: locking the name locks out the
  admin everywhere (malicious lockout, 6.1.1). Rejected.
- **Time-based LRU (`OrderedDict.move_to_end`) instead of insertion-order cap.**
  More code for the rare cap case; the minute sweep does the normal cleanup.

## 5. Cross-cutting concerns

**Security (OWASP ASVS 5.0; L1 for everything, L2 because the app has
authentication)**

| Requirement | Level | How | AC |
|---|---|---|---|
| 4.1.3 headers set by an intermediary cannot be overridden by the end user (`X-Forwarded-*`) | 2 | `TRUSTED_PROXIES`, right-most untrusted entry, peer fallback | 1–6 |
| 2.2.1 input validated against expected structure | 1 | every entry parsed as an IP address; anything else → peer | 4, 5 |
| 2.4.1 anti-automation against excessive calls | 2 | limits keyed by an address the client cannot choose; bounded state | 1–3, 10–13 |
| 6.1.1 documentation of rate limiting / anti-automation, configuration, no malicious lockout | 1 | README "Rate limiting" section; lockout is per client address, never per account | 18 (README check in review) |
| 6.3.1 brute-force controls implemented | 1 | failed Basic logins limited per client | 14–17 |
| 16.2.1 who/where in log entries | 2 | the address RFC 0011 logs is this `client_ip` | 1–3 |

Malicious lockout (6.1.1): an attacker can only exhaust the Basic limit of
their own key (address, or /64 for IPv6). Clients sharing one address (NAT,
or every client when `TRUSTED_PROXIES` is wrong for the deployment) share the
limit; the one-time warning in `client_ip` points at the misconfiguration.

Ceilings: per-process state (several replicas would each allow the limit);
IPv6 holders of a larger prefix (/48) get one key per /64; the private-range
default trusts every private peer (3.2). The cap drops the oldest-inserted
key, so an attacker with more than `MAX_KEYS` distinct keys can shorten
another key's memory; that needs 10 000 distinct real addresses.

**Failure modes**: invalid `TRUSTED_PROXIES` refuses boot. Wrong but valid
`TRUSTED_PROXIES` (proxy not listed): limits become per-proxy (shared), one
warning per process. Lock contention: critical sections are a few dict/deque
operations.

**Performance**: one header parse per limited request and per Basic request;
the sweep is O(keys) at most once a minute.

## 6. Acceptance criteria

Unit tests call `client_ip` with `starlette.requests.Request` built from a
scope (`{"type": "http", "client": (peer, 1234), "headers": [...]}`), so
repeated `X-Forwarded-For` lines are real. Settings via `override_settings`.

1. **Given** the default `TRUSTED_PROXIES` and peer `10.0.1.5` (Traefik),
   **when** `X-Forwarded-For: 203.0.113.7`, **then** `client_ip` is
   `203.0.113.7` → `test_default_trusts_a_proxy_on_a_private_network`
2. **Given** the default and peer `198.51.100.20` (public, direct), **when**
   `X-Forwarded-For: 192.0.2.99`, **then** `client_ip` is `198.51.100.20`,
   and one WARNING `Ignoring X-Forwarded-For from 198.51.100.20` on
   `app.client_address`, only once for two such requests
   → `test_v5_0_0_4_1_3_forged_header_from_untrusted_peer_does_not_change_the_key`
3. **Given** `TRUSTED_PROXIES=10.0.1.5`, peer `10.0.1.5`, **when**
   `X-Forwarded-For: 192.0.2.99, 203.0.113.7` (client-written entry first),
   **then** `203.0.113.7` → `test_v5_0_0_4_1_3_right_most_untrusted_entry_wins`
4. **Given** a trusted peer, **when** the header is `client-abc`,
   `203.0.113.7:443`, `[2001:db8::1]`, `203.0.113.7,,10.0.0.1` or
   `203.0.113.7\x1b[31m`, **then** `client_ip` is the peer, and one WARNING
   without the header value → `test_v5_0_0_2_2_1_malformed_header_falls_back_to_peer`
   (parametrised); an empty header gives the peer without a warning
   → `test_v5_0_0_2_2_1_empty_header_gives_the_peer_without_a_warning`
5. **Given** `TRUSTED_PROXIES=10.0.0.0/8`, peer `10.0.0.3`, **when**
   `X-Forwarded-For: 203.0.113.7, 10.0.0.2` (two proxies) or the same as two
   header lines, **then** `203.0.113.7` → `test_multiple_proxies_and_header_lines`
6. **Given** the default, peer `10.0.1.5`, **when** `X-Forwarded-For:
   192.168.1.20` (a LAN client, all entries trusted), **then**
   `192.168.1.20`; **given** `TRUSTED_PROXIES=none` and the same request,
   **then** `10.0.1.5` → `test_all_trusted_uses_left_most_and_none_trusts_nobody`
7. **Given** peer `::ffff:10.0.1.5` and `X-Forwarded-For: ::ffff:203.0.113.7`,
   **then** `203.0.113.7`; **given** no `request.client`, **then** `"unknown"`;
   **given** peer `testclient`, **then** `"testclient"`
   → `test_address_normalisation_and_non_ip_peers`
8. **Given** `TRUSTED_PROXIES=10.0.0.0/33`, **when** `Settings.validate` runs,
   **then** `ValueError` naming `TRUSTED_PROXIES`; **given** `TRUSTED_PROXIES=""`,
   **then** `trusted_proxy_networks` equals the default list
   → `test_trusted_proxies_setting_parsing` (in `tests/test_config.py`)
9. **Given** the `Dockerfile` and `Makefile`, **then** the `CMD` and the
   `dev` target contain `--no-proxy-headers` → `test_uvicorn_proxy_headers_are_off`
10. **Given** `rate_key`, **then** `rate_key("2001:db8:1:2:a::1") == rate_key("2001:db8:1:2:b::2") == "2001:db8:1:2::/64"`
    and `rate_key("203.0.113.7") == "203.0.113.7"` → `test_rate_key_groups_ipv6_by_64`
11. **Given** 3 keys with hits at t=0, one key with a hit at t=1.5 and one at
    t=50, **when** `_allow` runs for a new key at t=61, **then** the t=0 keys
    are gone and the others remain; **when** `_allow` runs again at t=62, **then**
    the t=1.5 key (idle since t=61.5) is still there, because the next sweep is
    due at t=121 → `test_idle_keys_are_evicted_once_per_window`
12. **Given** `MAX_KEYS` patched to 3, **when** 4 distinct keys hit, **then**
    `len(_hits) == 3` and the first key is gone → `test_key_count_is_capped`
13. **Given** the middleware on a sub-app with `TestClient(sub, client=("198.51.100.20", 1))`
    and `ratelimit_webhook_per_min=2`, **when** 3 requests with 3 different
    `X-Forwarded-For` values, **then** the third gets 429
    → `test_v5_0_0_2_4_1_forged_header_cannot_reset_the_limit`
14. **Given** Basic mode, rate limiting on, `ratelimit_login_per_min=3`,
    client `203.0.113.7` (via trusted peer), **when** 3 requests with a wrong
    password, **then** 3× 401; the 4th with a wrong password → 429
    `{"detail": "rate limit exceeded"}` without `WWW-Authenticate`; the 5th
    with the **correct** password → 429 as well
    → `test_v5_0_0_6_3_1_failed_basic_logins_are_limited`
15. **Given** the state of 14, **when** a request with the correct password
    comes from another client `203.0.113.8`, **then** 200; **when** the clock
    passes 60 s after the first failure, **then** client `203.0.113.7` with the
    correct password → 200 → `test_basic_limit_is_per_client_and_expires`
16. **Given** `ratelimit_login_per_min=3`, **when** one client sends 50
    requests with the correct password, **then** all 200 and no `basic:` key
    holds any entry → `test_successful_basic_requests_are_never_throttled`
17. **Given** 10 requests without `Authorization`, **then** all 401 and nothing
    counted; **given** `ratelimit_enabled=False` and 20 wrong passwords,
    **then** all 401 → `test_basic_limit_counts_only_wrong_credentials_and_obeys_the_switch`
18. **Given** `docker-compose.yaml`, **then** it passes `TRUSTED_PROXIES`
    (existing `test_compose_passes_every_setting_the_app_reads` covers it)

Checklist for the PR that implements this RFC:

- [x] Acceptance criteria above are covered by tests
- [x] README "Rate limiting" section and `TRUSTED_PROXIES` row written

## 7. Test plan

Unit tests for `client_address` and `ratelimit` (`_allow` gets `now`
explicitly; `_hits` and `_next_sweep` reset per test by the `fresh_limiter`
fixture), in-process HTTP tests for the Basic limit through
`TestClient(app.main.app, client=(...))` with
`override_settings(ratelimit_enabled=True, ...)` (the conftest default is off;
`_check_basic` reads it per request). The Basic tests move the clock by
replacing `app.auth.time` with a stub: patching `time.monotonic` itself would
also move the clock of the event loop `TestClient` runs in. `make lint`,
`make test` (99 % coverage gate), and `make smoke` because the `Dockerfile`
changes. Not tested: real Traefik; concurrency of the lock (reviewed).

## 8. Rollout and migration

Every merge to `main` deploys production (Coolify app on silvana).

Order:

1. The owner reads this local draft before implementation starts (status
   `draft` → `accepted` in this file, on the local branch).
2. Implementation on the same local branch, test first; `make lint`,
   `make test` and `make smoke` pass locally.
3. Only then push `feat/trusted-proxies-login-limit` and open one PR holding
   this document and the implementation, plus its tracking issue. No GitHub
   security advisory. The PR text describes the change, not how to abuse the
   old behaviour. The owner merges the PR himself or releases it explicitly;
   no agent merges it. Keep the time between push and merge short: the
   weakness is readable from the PR until it is deployed.
4. RFC 0011 is implemented after this PR is deployed.

Before the deploy (optional, recommended): set `TRUSTED_PROXIES` in the
Coolify environment to the subnet of the `coolify` network, so only that
network is trusted instead of all private ranges. On silvana:

```bash
docker network inspect coolify --format '{{(index .IPAM.Config 0).Subnet}}'
```

Old code ignores the unknown variable, so setting it first is safe. If nothing
is set, the default applies and Traefik's address (private) is trusted: same
per-client keys as today, for honest clients.

After the deploy, from a machine outside the server (`$URL` = public URL;
wait a minute between the blocks):

```bash
for i in $(seq 1 11); do curl -s -o /dev/null -w '%{http_code} ' -u admin:wrong-$i "$URL/admin"; done; echo
for i in $(seq 1 11); do curl -s -o /dev/null -w '%{http_code} ' -H "X-Forwarded-For: 192.0.2.$i" -u admin:wrong-$i "$URL/admin"; done; echo
```

Expect ten `401` then `429` in the first line, and in the second line `429`
throughout (the forged header does not create new keys; the first block's
failures are still within 60 s if run right away, otherwise ten `401` then
`429`). Then, from a different network (e.g. a phone), the admin UI with the
real password loads: the limit is per client, not per Traefik. The container
log shows no `Ignoring X-Forwarded-For` warning (if it does,
`TRUSTED_PROXIES` does not cover Traefik's address).

Operators of the public image: behind a proxy on a private network nothing to
do; behind a proxy with a public address set `TRUSTED_PROXIES` to it (the
warning says so); without a proxy nothing to do. Anyone who set
`FORWARDED_ALLOW_IPS` must move that list to `TRUSTED_PROXIES`.

Rollback: revert the PR (the merge deploys the revert); remove
`TRUSTED_PROXIES` if desired (ignored by the old code).

## 9. Open questions

None. Decided by the owner on 2026-12-07 (each as proposed in this RFC):

1. **Default of `TRUSTED_PROXIES`:** loopback plus the private ranges
   (`127.0.0.0/8,::1/128,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,fc00::/7`).
   An operator who wants it tighter sets the exact proxy address or subnet
   (or `none`). An empty default with a mandatory setting was rejected (4).
2. **Requests without credentials** do not count toward the failed-login
   limit; only wrong credentials count (3.2, AC 17).
3. **Publication:** document and implementation go out together in one PR
   from `feat/trusted-proxies-login-limit`; no GitHub security advisory; the
   owner merges that PR himself or releases it explicitly (8).

## 10. Changelog

| Date | Change |
|---|---|
| 2026-12-07 | Created (local branch only) |
| 2026-12-07 | Owner decisions on the three open questions recorded (9); rollout order (8) |
| 2026-12-07 | Accepted by the owner and implemented on the same branch. Corrections from the implementation: header validation happens before the walk (3.2 step 5); `none` case-insensitive, an entry-less list trusts nobody (3.2); the scheme note names the webhook URLs (3.2); memory bound measured, about 55 MiB instead of 10 MB (3.3); affected tests and `docs/deployment.md` (3.4); clock patching (7) |
