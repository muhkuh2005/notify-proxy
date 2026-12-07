"""Generic targets for the audit log

Revision ID: 0003_audit_log_targets
Revises: 0002_project_coolify_unique
Create Date: 2026-12-07

RFC 0013: `audit_log` records changes to every kind of object, not only
projects. `project_id`/`project_name` become `target_id`/`target_name` with a
`target_type`; existing rows become `target_type='project'` rows. New columns
`actor_id` and `detail` (names of changed fields). SQLite cannot drop or alter
columns in place, so batch mode rebuilds the table.

The downgrade keeps every row: project rows get `project_id`/`project_name`
back, rows of other types keep them NULL. Actor ids, non-project target ids and
`detail` are lost.
"""
import sqlalchemy as sa
from alembic import op

revision = "0003_audit_log_targets"
down_revision = "0002_project_coolify_unique"
branch_labels = None
depends_on = None


def upgrade() -> None:
    columns = {column["name"] for column in sa.inspect(op.get_bind()).get_columns("audit_log")}
    if "target_type" in columns:
        return  # built by Base.metadata.create_all from these models, then adopted by 0001
    with op.batch_alter_table("audit_log") as batch:
        batch.add_column(sa.Column("actor_id", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("target_type", sa.String(length=32), nullable=True))
        batch.add_column(sa.Column("target_id", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("target_name", sa.Text(), nullable=True))
        batch.add_column(sa.Column("detail", sa.Text(), nullable=True))
    op.execute("UPDATE audit_log SET target_type = 'project', target_id = project_id, target_name = project_name")
    with op.batch_alter_table("audit_log") as batch:
        batch.alter_column("target_type", existing_type=sa.String(length=32), nullable=False)
        batch.drop_column("project_id")
        batch.drop_column("project_name")


def downgrade() -> None:
    with op.batch_alter_table("audit_log") as batch:
        batch.add_column(sa.Column("project_id", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("project_name", sa.String(length=128), nullable=True))
    op.execute("UPDATE audit_log SET project_id = target_id, project_name = target_name "
               "WHERE target_type = 'project'")
    with op.batch_alter_table("audit_log") as batch:
        for column in ("actor_id", "target_type", "target_id", "target_name", "detail"):
            batch.drop_column(column)
