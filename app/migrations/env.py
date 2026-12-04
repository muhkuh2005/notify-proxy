"""Alembic environment.

The app passes its own connection in `config.attributes["connection"]`
(see `app.migrations.upgrade_to_head`). The `alembic` CLI does not, so it
falls back to the app engine built from DATABASE_URL. Offline (`--sql`) mode
is not supported: the revisions inspect the live schema.
"""
from alembic import context

import app.models  # noqa: F401  (registers every table on Base.metadata)
from app.database import Base

if context.is_offline_mode():
    raise SystemExit("Offline (--sql) mode is not supported: the revisions inspect the live schema.")


def _run(connection) -> None:
    # Batch mode: SQLite can only change a column's type or constraints by
    # rebuilding the table, which batch_alter_table does.
    context.configure(connection=connection, target_metadata=Base.metadata, render_as_batch=True)
    with context.begin_transaction():
        context.run_migrations()


_connection = context.config.attributes.get("connection")
if _connection is None:
    from app.database import engine
    from app.migrations import locked_connection

    with locked_connection(engine) as _connection:
        _run(_connection)
else:
    _run(_connection)
