"""Baseline: the schema as it stood before Alembic

Revision ID: 0001_baseline
Revises:
Create Date: 2026-12-05

An empty database gets every table as the models defined it at this point.

A database created before Alembic has no `alembic_version` table, so Alembic
runs this revision on it too. For those, a missing table is created and every
column the old start-up code added later (`ALTER TABLE ... ADD COLUMN` in
`app/main.py`) is added if it is missing, with exactly the old DDL. Nothing is
changed when the column is already there, so the revision is safe on any older
shape and safe to re-run. Uniqueness that the old code never added follows in
the next revision.

The DDL is frozen here on purpose: later model changes belong in new
revisions, not in this one.
"""
import sqlalchemy as sa
from alembic import op

revision = "0001_baseline"
down_revision = None
branch_labels = None
depends_on = None

_DESTINATION_TYPE = sa.Enum(
    "telegram", "ntfy", "mattermost", "slack", "discord", "email", name="destinationtype"
)
_FILTER_MODE = sa.Enum("all", "errors_only", "off", name="filtermode")


def _create_settings() -> None:
    op.create_table(
        "settings",
        sa.Column("key", sa.String(length=128), nullable=False),
        sa.Column("value", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("key"),
    )


def _create_users() -> None:
    op.create_table(
        "users",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("provider_sub", sa.String(length=255), nullable=False),
        sa.Column("email", sa.String(length=320), nullable=True),
        sa.Column("name", sa.String(length=255), nullable=True),
        sa.Column("role", sa.String(length=16), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("last_login", sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("provider", "provider_sub", name="uq_provider_sub"),
    )


def _create_audit_log() -> None:
    op.create_table(
        "audit_log",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("actor", sa.String(length=255), nullable=False),
        sa.Column("action", sa.String(length=64), nullable=False),
        sa.Column("project_id", sa.Integer(), nullable=True),
        sa.Column("project_name", sa.String(length=128), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )


def _create_projects() -> None:
    op.create_table(
        "projects",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("token", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("coolify_uuid", sa.String(length=128), nullable=True),
        sa.Column("coolify_project_name", sa.String(length=256), nullable=True),
        sa.Column("is_default", sa.Boolean(), nullable=False),
        sa.Column("filter_mode", _FILTER_MODE, nullable=False),
        sa.Column("coolify_server_uuid", sa.String(length=128), nullable=True),
        sa.Column("event_filter", sa.String(length=64), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("coolify_server_uuid"),
        sa.UniqueConstraint("coolify_uuid"),
        sa.UniqueConstraint("name"),
        sa.UniqueConstraint("token"),
    )


def _create_bots() -> None:
    op.create_table(
        "bots",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("type", _DESTINATION_TYPE, nullable=False),
        sa.Column("telegram_bot_token", sa.Text(), nullable=True),
        sa.Column("ntfy_url", sa.Text(), nullable=True),
        sa.Column("ntfy_token", sa.Text(), nullable=True),
        sa.Column("mattermost_url", sa.Text(), nullable=True),
        sa.Column("mattermost_token", sa.Text(), nullable=True),
        sa.Column("mattermost_team", sa.Text(), nullable=True),
        sa.Column("slack_url", sa.Text(), nullable=True),
        sa.Column("discord_url", sa.Text(), nullable=True),
        sa.Column("smtp_host", sa.Text(), nullable=True),
        sa.Column("smtp_port", sa.Integer(), nullable=True),
        sa.Column("smtp_user", sa.Text(), nullable=True),
        sa.Column("smtp_password", sa.Text(), nullable=True),
        sa.Column("smtp_from", sa.Text(), nullable=True),
        sa.Column("smtp_use_tls", sa.Boolean(), nullable=False),
        sa.Column("owner_id", sa.Integer(), nullable=True),
        sa.Column("visibility", sa.String(length=16), nullable=False),
        sa.ForeignKeyConstraint(["owner_id"], ["users.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("name"),
    )


def _create_destinations() -> None:
    op.create_table(
        "destinations",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("project_id", sa.Integer(), nullable=False),
        sa.Column("bot_id", sa.Integer(), nullable=True),
        sa.Column("type", _DESTINATION_TYPE, nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("filter_mode", _FILTER_MODE, nullable=True),
        sa.Column("event_filter", sa.String(length=64), nullable=True),
        sa.Column("last_test_ok", sa.Boolean(), nullable=True),
        sa.Column("telegram_chat_id", sa.Text(), nullable=True),
        sa.Column("telegram_chat_label", sa.Text(), nullable=True),
        sa.Column("ntfy_topic", sa.Text(), nullable=True),
        sa.Column("ntfy_priority", sa.Integer(), nullable=True),
        sa.Column("mattermost_target", sa.Text(), nullable=True),
        sa.Column("mattermost_channel_id", sa.Text(), nullable=True),
        sa.Column("email_to", sa.Text(), nullable=True),
        sa.Column("owner_id", sa.Integer(), nullable=True),
        sa.Column("visibility", sa.String(length=16), nullable=False),
        sa.Column("telegram_bot_token", sa.Text(), nullable=True),
        sa.Column("ntfy_url", sa.Text(), nullable=True),
        sa.Column("ntfy_token", sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(["bot_id"], ["bots.id"]),
        sa.ForeignKeyConstraint(["owner_id"], ["users.id"]),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"]),
        sa.PrimaryKeyConstraint("id"),
    )


# Dependency order: a table is created after the tables it references.
_TABLES = (
    ("settings", _create_settings),
    ("users", _create_users),
    ("audit_log", _create_audit_log),
    ("projects", _create_projects),
    ("bots", _create_bots),
    ("destinations", _create_destinations),
)

# The columns the pre-Alembic start-up code added to existing databases, with
# its exact DDL (NOT NULL columns need the DEFAULT to fill existing rows).
_LEGACY_COLUMNS = {
    "projects": (
        ("coolify_uuid", "TEXT"),
        ("is_default", "INTEGER NOT NULL DEFAULT 0"),
        ("filter_mode", "TEXT NOT NULL DEFAULT 'all'"),
        ("coolify_server_uuid", "TEXT"),
        ("coolify_project_name", "TEXT"),
        ("event_filter", "TEXT NOT NULL DEFAULT 'all'"),
    ),
    "destinations": (
        ("bot_id", "INTEGER REFERENCES bots(id)"),
        ("ntfy_topic", "TEXT"),
        ("telegram_chat_label", "TEXT"),
        ("filter_mode", "TEXT"),
        ("last_test_ok", "INTEGER"),
        ("mattermost_target", "TEXT"),
        ("mattermost_channel_id", "TEXT"),
        ("owner_id", "INTEGER REFERENCES users(id)"),
        ("visibility", "TEXT NOT NULL DEFAULT 'private'"),
        ("email_to", "TEXT"),
        ("ntfy_priority", "INTEGER"),
        ("event_filter", "TEXT"),
    ),
    "bots": (
        ("mattermost_url", "TEXT"),
        ("mattermost_token", "TEXT"),
        ("mattermost_team", "TEXT"),
        ("owner_id", "INTEGER REFERENCES users(id)"),
        ("visibility", "TEXT NOT NULL DEFAULT 'private'"),
        ("slack_url", "TEXT"),
        ("discord_url", "TEXT"),
        ("smtp_host", "TEXT"),
        ("smtp_port", "INTEGER"),
        ("smtp_user", "TEXT"),
        ("smtp_password", "TEXT"),
        ("smtp_from", "TEXT"),
        ("smtp_use_tls", "INTEGER NOT NULL DEFAULT 1"),
    ),
}


def upgrade() -> None:
    bind = op.get_bind()
    existing = set(sa.inspect(bind).get_table_names())
    for table, create in _TABLES:
        if table not in existing:
            create()

    inspector = sa.inspect(bind)  # fresh: the tables above may be new
    for table, columns in _LEGACY_COLUMNS.items():
        present = {column["name"] for column in inspector.get_columns(table)}
        for column, ddl in columns:
            if column not in present:
                op.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")


def downgrade() -> None:
    # This revision adopted databases that already held data; undoing it
    # would mean dropping every table. Refuse instead of wiping the data.
    raise RuntimeError(
        "Downgrading below 0001_baseline would drop every table and all data. "
        "Delete the database file instead if that is really what you want."
    )
