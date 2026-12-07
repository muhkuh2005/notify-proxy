"""Enforce unique Coolify UUIDs on projects

Revision ID: 0002_project_coolify_unique
Revises: 0001_baseline
Create Date: 2026-12-05

The model declares `projects.coolify_uuid` and `projects.coolify_server_uuid`
unique, but the pre-Alembic start-up code added both columns to existing
databases without that constraint. Databases created from the models already
have it (inline UNIQUE); the others get a unique index.

Duplicate values stop the upgrade with a message naming the projects instead
of deleting anything: which project keeps the UUID is the operator's call.
"""
from collections import defaultdict

import sqlalchemy as sa
from alembic import op

revision = "0002_project_coolify_unique"
down_revision = "0001_baseline"
branch_labels = None
depends_on = None

_COLUMNS = ("coolify_uuid", "coolify_server_uuid")


def _index_name(column: str) -> str:
    return f"uq_projects_{column}"


def _is_unique(inspector, column: str) -> bool:
    constraints = inspector.get_unique_constraints("projects")
    # Auto indexes too: a column-level `UNIQUE` shows up only as one of those.
    indexes = [ix for ix in inspector.get_indexes("projects", include_auto_indexes=True) if ix["unique"]]
    return any(c["column_names"] == [column] for c in constraints + indexes)


def _duplicates(bind, column: str) -> list[str]:
    rows = bind.execute(sa.text(
        f"SELECT id, name, {column} FROM projects WHERE {column} IN ("
        f"SELECT {column} FROM projects WHERE {column} IS NOT NULL "
        f"GROUP BY {column} HAVING COUNT(*) > 1) ORDER BY {column}, id"
    )).all()
    projects = defaultdict(list)
    for project_id, name, value in rows:
        projects[value].append(f"#{project_id} {name!r}")
    return [f"{column}={value!r} is used by projects {', '.join(names)}"
            for value, names in projects.items()]


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    missing = [column for column in _COLUMNS if not _is_unique(inspector, column)]

    problems = [problem for column in missing for problem in _duplicates(bind, column)]
    if problems:
        raise RuntimeError(
            "Cannot make the Coolify UUIDs of projects unique: "
            + "; ".join(problems)
            + ". Clear the value (set it to NULL) on all but one project of each "
            "group, then start notify-proxy again. Nothing was deleted. The image has "
            "no sqlite3 CLI; with the data volume mounted, for example: python -c "
            f"\"import sqlite3; c = sqlite3.connect('{bind.engine.url.database}'); "
            "c.execute('UPDATE projects SET <column> = NULL WHERE id = <id>'); c.commit()\""
        )

    for column in missing:
        op.create_index(_index_name(column), "projects", [column], unique=True)


def downgrade() -> None:
    present = {ix["name"] for ix in sa.inspect(op.get_bind()).get_indexes("projects")}
    for column in _COLUMNS:
        if _index_name(column) in present:
            op.drop_index(_index_name(column), table_name="projects")
