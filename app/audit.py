"""Audit log of admin changes (RFC 0013).

`record` only adds a row to the caller's session: the caller's next commit
writes it together with the change, and a rollback discards both. A row holds
the fact only (who, when, what, which object, names of changed fields), never
a value, so no secret can reach it.
"""
from sqlalchemy import inspect
from sqlalchemy.orm import Session

from .models import AuditLog, Destination, Project, User

SYSTEM = "system"  # actor of automatic changes


def record(db: Session, actor: User | None, action: str, target_id: int | None = None,
           target_name: str | None = None, detail: str | None = None) -> None:
    """Add one AuditLog row to db; the caller's next commit writes it with the change.

    actor None means the app itself: actor=SYSTEM, actor_id=None. Otherwise
    actor=actor.display, actor_id=actor.id (None for the Basic admin, whose
    User object is transient). target_type is the part of action before the
    first dot ("bot.updated" -> "bot").
    """
    db.add(AuditLog(
        actor=actor.display if actor else SYSTEM,
        actor_id=actor.id if actor else None,
        action=action,
        target_type=action.split(".", 1)[0],
        target_id=target_id,
        target_name=target_name,
        detail=detail,
    ))


def changed_fields(obj) -> str | None:
    """Comma-separated names of obj's column attributes changed since load or
    last flush, in mapper order; None when nothing changed. A value set to
    what it already was counts as unchanged."""
    state = inspect(obj)
    names = [a.key for a in state.mapper.column_attrs if state.attrs[a.key].history.has_changes()]
    return ",".join(names) or None


def destination_name(project: Project, dest: Destination) -> str:
    """f"{project.name} / {bot name, or the destination type without a bot}".
    Never the chat id, topic, channel or e-mail recipient."""
    return f"{project.name} / {dest.bot.name if dest.bot else dest.type.value}"
