# RFC-0013: Audit log for all admin changes

| Field | Value |
|---|---|
| Status | `implemented` |
| Author | muhkuh2005 |
| Created | 2026-12-07 |
| Updated | 2026-12-07 |
| Tracking issue | #92 |

> **Written for an implementing agent, not only for humans.**
> Anything you leave implicit will be invented. Name real file paths, real type
> names, real commands. Prefer a concrete example over a description of one.
> This document is the artifact that is iterated on — the code is the output.
> When the code and this document disagree, this document is wrong: fix it here first.

## 1. Context and scope

`app/models.py:AuditLog` (table `audit_log`: `id`, `created_at`, `actor`,
`action`, `project_id`, `project_name`) is written in exactly one place:
`app/routes/admin.py:project_regenerate_token` adds
`action="project.token_regenerated"`. It is shown only on the project page
(`app/templates/project_edit.html`, query in `app/routes/admin.py:project_edit`,
last 10 rows of that project, admins only).

Every other state change leaves no trace: 27 POST routes create, change or
delete users, projects, destinations, bots and settings
(`grep -nE '@router\.(post|put|delete|patch)\(' app/routes/*.py`, minus the two
webhook receivers), and the app itself disables undeliverable destinations and
creates or promotes users at login. After a misconfiguration or a takeover of an
admin account nobody can tell who changed what.

This RFC records every such change in `audit_log`, gives the table generic
target columns, and adds an admin page `/admin/audit`. It touches
`app/models.py`, a new `app/audit.py`, a new Alembic revision,
`app/routes/admin.py`, `app/routes/auth.py`, `app/routes/webhook.py`,
`app/auth.py`, `app/services/coolify_sync.py` and two templates plus one new
template.

It does **not** touch security events (failed logins, denials, rate limits):
those stay log lines on the logger `app.security` (`app/security_log.py`,
RFC 0011). The two never mix: an audit row is a durable change of data, a
security event is an access decision.

## 2. Goals / Non-goals

**Goals**
- Every state-changing admin route (table in 3.2) writes exactly one audit row
  per change it makes, in the same database transaction as the change.
- The automatic changes write rows with the actor `system`: a destination
  disabled by the dispatcher, a user created or promoted at login.
- A row holds the fact only: actor display name, actor user id (NULL for the
  Basic admin and `system`), time (UTC), action, target type, target id,
  target name, and for updates the names of the changed fields. Never a value.
- Existing rows survive the schema change as `target_type='project'` rows.
- Admins read the whole log at `/admin/audit` (newest first, 50 per page); the
  project page keeps its list of that project's entries.

**Non-goals**
- A log line per change, shipping to a SIEM, tamper-evidence (hash chains,
  append-only storage). Storage is the database only (owner decision 5).
- Retention, clean-up, export, search or filters on the page (owner decision 5:
  no retention limit, no clean-up code).
- Old and new values of changed fields, including non-secret ones such as the
  filter mode (owner decision 3: names only).
- Logging reads (page views), test sends that persist nothing, verification
  polls that find no code, and starting a verification
  (`GET /admin/destinations/{dest_id}/verify-start` keeps its code in memory).
- Recording `last_login` or the name and e-mail refresh that `upsert_user`
  does on every login: owner decision 2 names only creation and promotion.
- Security events (RFC 0011), the webhook receivers (`/webhook/*` change no
  admin data).
- Per-project audit entries for destinations on the project page (the page
  lists rows whose target is the project; `/admin/audit` lists everything).

## 3. Design

### 3.1 Overview

A new module `app/audit.py` has one function that adds an `AuditLog` row to the
caller's session, and one that lists the changed column names of an ORM object.
Every route calls `audit.record(...)` after it has changed its objects and
before its `db.commit()`, so the change and the row are committed (or rolled
back) together. Where the commit happens inside a helper
(`settings_store.set_setting`, `settings_store.delete_setting`,
`coolify_sync.sync_projects`, `auth.upsert_user`), the row is added before that
helper commits.

### 3.2 Interfaces

```python
# app/audit.py
SYSTEM = "system"  # actor of automatic changes

def record(db: Session, actor: User | None, action: str, target_id: int | None = None,
           target_name: str | None = None, detail: str | None = None) -> None:
    """Add one AuditLog row to db; the caller's next commit writes it with the change.

    actor None means the app itself: actor=SYSTEM, actor_id=None. Otherwise
    actor=actor.display, actor_id=actor.id (None for the Basic admin, whose
    User object is transient). target_type is the part of action before the
    first dot ("bot.updated" -> "bot").
    """

def changed_fields(obj) -> str | None:
    """Comma-separated names of obj's column attributes changed since load or
    last flush, in mapper order; None when nothing changed. Uses
    sqlalchemy.inspect(obj).attrs[<key>].history.has_changes(), which treats a
    value set to what it already was as unchanged."""

def destination_name(project: Project, dest: Destination) -> str:
    """f"{project.name} / {bot name, or the destination type without a bot}".
    Never the chat id, topic, channel or e-mail recipient."""
```

`target_name` is the object's name at the time of the change: `Project.name`,
`Bot.name`, `User.display`, `destination_name(...)`, the setting key
`verification_bot_token`; NULL for `coolify.synced`. For a rename (`bot.updated`
with `name` in `detail`) it is the new name.

`detail` is, for `*.updated`, `destination.verified` and `destination.tested`,
`audit.changed_fields(obj)` (None when the request changed nothing); for
`coolify.synced`, `f"created={n_created},updated={n_updated}"`; NULL otherwise.

**Routes and actions** (the actor is the logged-in user, `admin` with
`actor_id` NULL in Basic mode):

| # | Route | Action | target_id / target_name | detail |
|---|---|---|---|---|
| 1 | `POST /admin/users/{user_id}/approve` | `user.approved` | user id / `User.display` | — |
| 2 | `POST /admin/users/{user_id}/block` | `user.blocked` | same | — |
| 3 | `POST /admin/users/{user_id}/promote` | `user.promoted` | same | — |
| 4 | `POST /admin/users/{user_id}/demote` | `user.demoted` | same | — |
| 5 | `POST /admin/users/{user_id}/delete` | `user.deleted` | same | — |
| 6 | `POST /admin/projects/new` | `project.created` | project | — |
| 7 | `POST /admin/projects/{project_id}/destinations/add` | `destination.created` (both branches: normal and pending Telegram verification); plus `destination.tested` when a test message is sent (3.5) | destination / `destination_name` | — |
| 8 | `POST /admin/destinations/{dest_id}/filter` | `destination.updated` | destination | `filter_mode` |
| 9 | `POST /admin/destinations/{dest_id}/events` | `destination.updated` | destination | `event_filter` |
| 10 | `POST /admin/destinations/{dest_id}/visibility` | `destination.updated` | destination | `visibility` |
| 11 | `POST /admin/destinations/{dest_id}/toggle` | `destination.enabled` or `destination.disabled`; plus `destination.tested` when enabling a Telegram destination sends a test | destination | — |
| 12 | `POST /admin/destinations/{dest_id}/delete` | `destination.deleted` | destination | — |
| 13 | `POST /admin/projects/{project_id}/delete` | `project.deleted` (its destinations go with it; no row per destination) | project | — |
| 14 | `POST /admin/projects/{project_id}/regenerate-token` | `project.token_regenerated` | project | — |
| 15 | `POST /admin/projects/{project_id}/filter` | `project.updated` | project | `filter_mode` |
| 16 | `POST /admin/projects/{project_id}/events` | `project.updated` | project | `event_filter` |
| 17 | `POST /admin/projects/{project_id}/set-default` | `project.default_set` (clearing the flag on the previous default is part of it) | project | — |
| 18 | `POST /admin/projects/{project_id}/unset-default` | `project.default_unset` | project | — |
| 19 | `POST /admin/sync-coolify` | `coolify.synced`, one row per sync (owner decision 7) | NULL / NULL | `created=N,updated=M` |
| 20 | `POST /admin/destinations/{dest_id}/test` | `destination.tested` (persists `last_test_ok`, may persist a re-resolved Telegram chat id, so it is a durable change: owner decision 1) | destination | changed fields, e.g. `last_test_ok` |
| 21 | `POST /admin/settings` | `setting.updated`, only when a token was submitted (an empty form changes nothing) | NULL / `verification_bot_token` | — |
| 22 | `POST /admin/settings/clear-verification-bot` | `setting.deleted` | NULL / `verification_bot_token` | — |
| 23 | `POST /admin/bots/new` | `bot.created` | bot | — |
| 24 | `POST /admin/bots/{bot_id}` | `bot.updated` | bot (new name) | changed fields, e.g. `name,smtp_password` |
| 25 | `POST /admin/bots/{bot_id}/visibility` | `bot.updated` | bot | `visibility` |
| 26 | `POST /admin/bots/{bot_id}/delete` | `bot.deleted` | bot | — |
| 27 | `POST /admin/destinations/{dest_id}/verify-poll` | on a found code: `destination.verified`, then `destination.tested` when the bot sends a test; no row when the code is not found (nothing changes) | destination | `enabled,telegram_chat_id` (mapper order) |

Rows 8–10, 15, 16, 25: when the submitted value equals the stored one the row
is still written, with `detail` NULL (the admin did save). A request that fails
validation (400/403/404) writes nothing.

**Automatic changes** (actor `system`, `actor_id` NULL):

| Where | Action | target |
|---|---|---|
| `app/routes/webhook.py:_dispatch`, destinations whose send raised `PermanentSendError` | `destination.disabled`, one row per destination | destination / `destination_name(project, dest)` |
| `app/auth.py:upsert_user`, new user (OAuth callback and proxy login via `_proxy_user`) | `user.created` | user / `User.display` |
| `app/auth.py:upsert_user`, new user made admin (first user, or verified admin e-mail) | `user.created` and `user.promoted` | same |
| `app/auth.py:upsert_user`, existing user whose role becomes `admin` (verified admin e-mail) | `user.promoted` | same |

**Page** `GET /admin/audit?page=<int ≥ 1, default 1>`, guard `require_admin`
(403 for non-admins via `AccessDenied`, 403 for blocked admins, 401 without
Basic credentials), `page < 1`, `page > 1000000` or not an integer → 422
(FastAPI `Query(ge=1, le=1_000_000)`; without the upper bound a huge number
overflows SQLite's 64-bit OFFSET and the page answers 500).
50 rows per page ordered by `id` descending (the insert order; `created_at`
can tie). Columns: When (`%Y-%m-%d %H:%M:%S UTC`), Who (actor, `#actor_id`
when set), Action, Target (`target_type`, name, `#target_id` when set), Fields
(`detail`). "← Newer" links to `page-1` when `page > 1`, "Older →" to `page+1`
when a 51st row exists (query with `limit(51)`). An empty page shows "No
entries." The template extends `base.html`, uses existing CSS classes plus one new rule
`.nowrap { white-space: nowrap; }` in `app/static/style.css` (keeps the When cell on
one line at 1280 px) and
contains no `<script>` and no `style` attribute, so it keeps working when the
`'unsafe-inline'` sources of the CSP in `app/security_headers.py` (still
needed by older templates) are dropped. Jinja
autoescaping encodes all values.

Example row as rendered (fake values):

```text
2026-12-07 18:57:35 UTC | alice #3 | bot.updated | bot ops-ntfy #1 | name,ntfy_token
```

Navigation: `app/templates/base.html` gets `<a href="/admin/audit"
class="nav-link">Audit</a>` inside the existing `{% if user and user.is_admin %}`
block. The project page keeps its table (last 10 rows), now filtered by
`target_type == "project" and target_id == project.id`.

### 3.3 Data model and storage

```python
class AuditLog(Base):
    __tablename__ = "audit_log"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now_utc)
    actor: Mapped[str] = mapped_column(String(255), nullable=False)        # display name or "system"
    actor_id: Mapped[int | None] = mapped_column(Integer, nullable=True)    # users.id, no FK
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    target_type: Mapped[str] = mapped_column(String(32), nullable=False)    # project|destination|bot|user|setting|coolify
    target_id: Mapped[int | None] = mapped_column(Integer, nullable=True)   # no FK
    target_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    detail: Mapped[str | None] = mapped_column(Text, nullable=True)         # changed field names / sync counts
```

No foreign keys and denormalised names, so a row stays readable after its
actor or target is deleted (owner decision 4). `target_name` is `Text`: a
destination name is up to 128 + 3 + 128 characters. `detail` holds the changed
field names (owner decision 4's "column for the changed field names") and, for
`coolify.synced`, the two counts of owner decision 7; no other use.

**Migration** `app/migrations/versions/0003_audit_log_targets.py`
(`down_revision = "0002_project_coolify_unique"`):

- upgrade (nothing to do when `audit_log` already has `target_type`: a
  database built by `Base.metadata.create_all` from these models and adopted
  by `0001_baseline`, see `tests/test_migrations.py:test_create_all_database_is_adopted`;
  `0001` and `0002` tolerate that shape the same way):
  1. `batch_alter_table("audit_log")`: add `actor_id` Integer NULL,
     `target_type` String(32) NULL, `target_id` Integer NULL, `target_name`
     Text NULL, `detail` Text NULL.
  2. `UPDATE audit_log SET target_type = 'project', target_id = project_id,
     target_name = project_name`.
  3. `batch_alter_table("audit_log")`: `target_type` NOT NULL, drop
     `project_id`, `project_name` (SQLite rebuilds the table).
- downgrade:
  1. `batch_alter_table`: add `project_id` Integer NULL, `project_name`
     String(128) NULL.
  2. `UPDATE audit_log SET project_id = target_id, project_name = target_name
     WHERE target_type = 'project'`. Rows of other types keep `project_id`
     NULL (no row is deleted; the old code shows only per-project rows).
  3. `batch_alter_table`: drop `actor_id`, `target_type`, `target_id`,
     `target_name`, `detail`.

Existing rows get `actor_id` NULL (unknown) and `detail` NULL. Retention:
none, rows are kept forever (owner decision 5). The table is authoritative;
nothing derives from it.

### 3.4 Affected code

| Path | Change |
|---|---|
| `app/audit.py` | new: `SYSTEM`, `record`, `changed_fields`, `destination_name` |
| `app/models.py` | `AuditLog` columns as in 3.3; docstring |
| `app/migrations/versions/0003_audit_log_targets.py` | new revision (3.3) |
| `app/routes/admin.py` | `audit.record` in the 22 routes of 3.2; `flush()` before `record` where a new id is needed (rows 6, 7, 23); `_test_and_redirect` writes `destination.tested` and commits once; `project_edit` filter on `target_type`/`target_id`; new route `audit_page` |
| `app/routes/auth.py` | `audit.record` in the 5 user routes |
| `app/routes/webhook.py` | `_dispatch` records `destination.disabled` before its commit |
| `app/auth.py` | `upsert_user` records `user.created` / `user.promoted` before its commit (`flush()` for the new id) |
| `app/services/coolify_sync.py` | `sync_projects(db, actor: User)` records `coolify.synced` before its commit |
| `app/templates/audit.html` | new page |
| `app/static/style.css` | `.nowrap` for the When cell of the audit page |
| `app/templates/base.html` | nav link "Audit" for admins |
| `app/templates/project_edit.html` | unchanged markup (reads `a.actor`, `a.action`, `a.created_at`) |
| `tests/test_audit_log.py` | new: acceptance criteria 1–16 |
| `tests/test_migrations.py` | acceptance criteria 17, 18 |
| `tests/test_admin_routes.py`, `tests/test_admin_workflows.py`, `tests/test_coolify_sync.py` | follow the new columns and the `sync_projects` signature |
| `tests/test_admin_routes.py`, `tests/test_authz.py`, `tests/test_dispatch.py`, `tests/test_security_log.py`, `tests/test_coolify_sync.py` | their table-wiping fixtures also wipe `audit_log` (the routes now write rows, and ids are reused) |

### 3.5 Constraints and invariants

- **Same transaction (owner decision 8).** `record` only calls `db.add`; the
  row reaches the database with the route's next `commit()`. No route commits
  between its change and its `record` call. If the commit fails, neither
  exists; if `record` raises, the route never commits its change.
- **`_test_and_redirect` commits once.** Today it commits a re-resolved chat id,
  then awaits the send, then commits `last_test_ok`. It now keeps the
  re-resolved id pending (autoflush is off, so no write lock is held during the
  send) and commits it with `last_test_ok` and the `destination.tested` row.
  Callers that changed something before (rows 7, 11, 27) have committed their
  own row first, so one request can write two rows (e.g. `destination.created`
  then `destination.tested`), each with its change.
- **Never a value.** `record` takes no value argument; `detail` is built only
  by `changed_fields` (names) or from two integers. Secrets (project tokens,
  bot tokens, SMTP password, Slack/Discord webhook URLs, the verification bot
  token) and e-mail recipients, chat ids, topics and channel targets never
  reach a row.
- **`target_type` is the action prefix**, so the type and the action never
  disagree.
- Response codes, redirects and bodies of all existing routes stay as they are.

## 4. Alternatives considered

- **SQLAlchemy session events (`before_flush`) writing rows automatically.**
  Catches every change without touching routes, but cannot tell the actor
  (no request in the event), records `last_login` and other noise, and turns
  one request into a row per touched object (e.g. set-default clears the old
  default). Rejected: explicit calls name the action the admin took.
- **A FastAPI dependency or middleware that logs every POST.** Knows the actor
  but not the target id of a created object or whether the change committed;
  it would write rows for 400/403 responses. Rejected.
- **Keep `project_id`/`project_name` and add `bot_id`, `user_id`, ...** One
  nullable column per target type. Rejected by owner decision 4 (generic
  columns).
- **Old and new values with secrets masked.** Rejected by owner decision 3; a
  mask list misses the next secret field.
- **A separate JSON column for sync counts.** Would add a column for one action;
  the counts fit `detail`.
- **One row per project on Coolify sync.** Rejected by owner decision 7.

## 5. Cross-cutting concerns

**Security (OWASP ASVS 5.0, level 2: the app has authentication and stores
personal data)**

| Requirement | Level | How | AC |
|---|---|---|---|
| 8.2.1 function-level access only with explicit permission | 1 | `/admin/audit` uses `require_admin` | 11, 12 |
| 8.3.1 authorization enforced server-side | 1 | guard in the route, nothing hidden client-side only; nav link is a convenience | 11, 12 |
| 16.2.1 each entry has when, where, who, what | 2 | `created_at` (UTC), `actor` + `actor_id`, `action`, `target_*`, `detail` | 1, 2 |
| 16.2.2 timestamps in UTC | 2 | `now_utc()`; the page appends `UTC` | 11 |
| 16.2.5 sensitive data by protection level | 2 | no values at all, field names only | 9 |
| 16.3.2 / 16.3.3 security-relevant events recorded | 2 | admin changes incl. promotions, blocks, token rotation, automatic disabling | 1, 6, 7 |
| 16.4.2 logs protected from unauthorized access | 2 | page admin-only; no route edits or deletes rows. The database file itself is as protected as the rest of the data (residual risk below) | 11, 12 |
| 1.2.1 output encoding for HTML | 1 | Jinja autoescape for every value, incl. user-controlled names | 14 |
| 3.4.3 CSP | 2 | page needs no script or inline style; the policy is unchanged | 15 |
| 14.2.4 / 14.1.2 data protection rules for logs | 2 | rows contain names of people (actor, user targets): personal data, admin-only | 9, 11 |

Residual risk (16.4.2/16.4.3): anyone with write access to the SQLite file can
alter or delete rows; there is no tamper-evidence and no off-host copy
(non-goals, owner decision 5).

**Privacy**: actor names and user targets are personal data, kept without
limit (owner decision 5). Deleting a user does not remove their name from old
rows (owner decision 4: the log survives deletion).

**Performance/cost**: one INSERT per change in an existing transaction; the
page reads at most 51 rows by primary key. The table grows without bound; at
admin-change rates (tens per day) this stays small.

**Observability**: no log line (owner decision 5).

**Failure modes**: a failed commit rolls back change and row together (3.5);
`get_db` rolls back on an exception.

## 6. Acceptance criteria

`tests/test_audit_log.py` unless noted. Basic-mode HTTP tests use
`TestClient(app.main.app)` with `auth=("admin", "test-password")` and the
shared-session `db` fixture pattern of `tests/test_admin_routes.py`; notifier
calls are stubbed as there. OAuth tests use the `_session_client(uid)` pattern
of `tests/test_security_log.py` with
`override_settings(oauth_enabled_providers=("github",), proxy_auth_enabled=False)`.

1. **Given** Basic mode and the objects each route needs, **when** each of the
   27 routes of 3.2 is called successfully, **then** it writes the rows of its
   table line (action, `target_type`, `target_id`, `target_name`, `detail`),
   each with `actor='admin'`, `actor_id` NULL and a `created_at` within the
   test's run time → `test_every_admin_route_writes_its_audit_row` (parametrised)
2. **Given** OAuth mode and an admin `alice` with a session, **when** she
   creates a project, **then** the row has `actor` = `alice.display` and
   `actor_id` = `alice.id` → `test_oauth_admin_is_recorded_with_name_and_id`
3. **Given** an e-mail bot, **when** `POST /admin/bots/{id}` changes only
   `smtp_password` and `name`, **then** `detail == "name,smtp_password"` and the
   row's `target_name` is the new name; **when** the same form is posted again,
   **then** a second row with `detail` NULL →
   `test_update_records_changed_field_names_only`
4. **Given** a request that fails validation (unknown id 404, bad filter 400,
   other user's bot 403), **then** no row → `test_failed_request_writes_no_row`
5. **Given** a Telegram destination, **when** `verify-poll` finds no code,
   **then** no row; **when** it finds the code, **then** `destination.verified`
   with `detail == "enabled,telegram_chat_id"` and `destination.tested` →
   `test_verify_poll_records_only_a_found_code`
6. **Given** Coolify returns 2 new applications, 1 known by name and 1 linked
   server, **when** `POST /admin/sync-coolify`, **then** exactly one row
   `coolify.synced`, `target_type='coolify'`, `detail == "created=2,updated=1"`
   → `test_coolify_sync_writes_one_row_with_counts`
7. **Given** a destination whose send raises `PermanentSendError`, **when**
   `_dispatch` runs (directly and through `_dispatch_in_background`), **then**
   one `destination.disabled` row with `actor='system'`, `actor_id` NULL and the
   destination's name → `test_dispatcher_disable_is_recorded_as_system`
8. **Given** OAuth, **when** `upsert_user` creates a first user (admin) and a
   second user (pending), **then** rows `user.created`+`user.promoted` and
   `user.created`, all actor `system`; **when** the second logs in again
   unchanged, **then** no row; **when** a verified admin e-mail promotes an
   existing user, **then** `user.promoted`; **and** a new proxy user via
   `_proxy_user` writes `user.created` → `test_login_creation_and_promotion_are_recorded_as_system`
9. **Given** every route of 3.2 called with secret marker values in every form
   field (`telegram_bot_token`, `ntfy_token`, `mattermost_token`, `slack_url`,
   `discord_url`, `smtp_password`, `smtp_user`, `email_to`,
   `verification_bot_token`, `telegram_chat_id`, `ntfy_topic`,
   `mattermost_target`) and the project tokens before and after
   regeneration, **then** no column of any `audit_log` row contains any marker
   → `test_no_secret_value_reaches_any_audit_row`
10. **Given** a bot update whose commit fails (rename to an existing bot's name,
    `IntegrityError`), **then** no row and the old name stays; **given**
    `audit.record` raising, **when** a project filter is posted, **then** the
    filter is unchanged → `test_row_and_change_share_one_transaction`
11. **Given** 51 rows, **when** an admin opens `/admin/audit`, **then** 200, the
    newest 50 newest-first with "Older →" and no "Newer"; `?page=2` shows the
    oldest row with "← Newer"; `?page=0` and `?page=99999999999999999999` → 422; the nav of an admin page shows
    `href="/admin/audit"`, a non-admin's does not →
    `test_audit_page_lists_newest_first_and_paginates`
12. **Given** OAuth, **when** an approved non-admin or a blocked admin opens
    `/admin/audit`, **then** 403; Basic without credentials → 401 →
    `test_audit_page_is_admin_only`
13. **Given** rows for project A, project B and a destination of A, **when**
    an admin opens A's page, **then** only A's project row appears →
    `test_project_page_lists_only_its_project_rows`
14. **Given** a bot named `<script>alert(1)</script>`, **when** it is created
    and `/admin/audit` is opened, **then** the page contains
    `&lt;script&gt;alert(1)&lt;/script&gt;` and not the raw tag →
    `test_audit_page_escapes_names`
15. **Given** `/admin/audit`, **then** the response has no `<script` and no
    `style="`, and the `Content-Security-Policy` header equals
    `app.security_headers.CSP` → `test_audit_page_needs_no_script_or_inline_style`
16. **Given** a row for user `bob` and bot `b`, **when** both are deleted,
    **then** the earlier rows keep `actor`/`target_name` →
    `test_rows_survive_deletion_of_actor_and_target`
17. (`tests/test_migrations.py`) **Given** a database at `0002` with two old
    rows (`project_id=1, project_name='p'` and `project_id NULL`), **when**
    upgraded to head, **then** both rows exist with `target_type='project'`,
    `target_id`/`target_name` copied, `actor_id`/`detail` NULL, and the columns
    `project_id`/`project_name` are gone →
    `test_0003_moves_old_audit_rows_to_project_targets`
18. (`tests/test_migrations.py`) **Given** a head database with a `project`
    row and a `bot` row, **when** downgraded to `0002`, **then** the table has
    the old columns exactly, the project row has `project_id`/`project_name`
    back, the bot row has them NULL and nothing was deleted →
    `test_0003_downgrade_restores_the_old_shape`

The existing model/migration checks (`test_empty_database_gets_exactly_the_model_schema`,
`_assert_model_columns`) cover that the revision matches the model.

Checklist for the PR that implements this RFC:

- [x] Acceptance criteria above are covered by tests
- [ ] Screenshots vorher/nachher angehaengt (project page and navigation before;
      project page and `/admin/audit` after; 1280x800; the app has one theme)

## 7. Test plan

Unit and in-process HTTP tests (pytest + `TestClient`), as the existing admin
tests do: shared-session `db` fixture, stubbed notifiers, respx for Coolify,
the OAuth session wrapper of `tests/test_security_log.py`. Migration tests
build SQLite files with frozen SQL as `tests/test_migrations.py` does. Run
`make lint` and `make test` (99 % line and branch coverage).

Manual check before merge (not automated): a database written by `origin/main`
(revision 0002, with `project.token_regenerated` rows) is started with the new
code locally and in the hardened container (`docker run --user 10001:10001
--read-only --tmpfs /tmp --cap-drop ALL --security-opt no-new-privileges:true
--memory 256m -e DATABASE_URL=sqlite:////tmp/np.db ...`), then downgraded with
`DATABASE_URL=... .venv/bin/alembic downgrade 0002_project_coolify_unique`.

Not tested: concurrency between two admins (SQLite serialises writers).

## 8. Rollout and migration

Merging to `main` deploys production; the app runs revision 0003 on start
(`upgrade_to_head`). Existing `project.token_regenerated` rows become
`target_type='project'` rows; nothing is deleted. No flag.

After the deploy: open `/admin/audit` as admin; the old rows are listed with
target `project`. Change a project filter and see a `project.updated` row with
`filter_mode`.

Rollback: an image rollback alone keeps the database at 0003 and the old code
then fails on `audit_log.project_id` (the start-up check only skips an unknown
revision, it does not adapt the schema). So roll back the schema first, with
the new image, then deploy the old image:

```bash
docker exec <container> python -c "from alembic import command; from app.database import engine; from app.migrations import alembic_config, locked_connection
with locked_connection(engine) as c: command.downgrade(alembic_config(c), '0002_project_coolify_unique')"
```

(The image has no `pyproject.toml`, so the `alembic` CLI finds no
configuration there; the snippet uses the app's own config as
`upgrade_to_head` does.) Rows of other target types survive the
downgrade with `project_id` NULL; actor ids, target ids of non-project rows
and `detail` are lost.

## 9. Open questions

None. All design decisions were made by the owner on 2026-12-07 (scope, system
actor, facts only, generic schema, database only without retention, admin
page, one row per Coolify sync, same transaction).

## 10. Changelog

| Date | Change |
|---|---|
| 2026-12-07 | Created, status `accepted` (owner decisions 1–8) |
| 2026-12-07 | Corrected to the code: `detail` of row 27/AC 5 in mapper order (`enabled,telegram_chat_id`); 0003 upgrade skips a table already in the new shape (create_all databases); page number capped at 1000000 (SQLite OFFSET overflow answered 500); CSP wording; test fixtures that wipe `audit_log`. Status `implemented` |
