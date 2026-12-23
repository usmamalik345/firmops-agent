"""Postgres row-level security as a second wall behind the app scope check.

SQLite has no RLS. The predicate below is what the policies in sql/rls.sql express,
and the tests lock that predicate. On Postgres the app sets the GUCs per transaction.
"""

from __future__ import annotations

import contextvars
import logging

from sqlalchemy import event, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.orm import Session

from app.config import ROOT

logger = logging.getLogger("firmops")
_ACTOR: contextvars.ContextVar[object | None] = contextvars.ContextVar("firmops_rls_actor", default=None)
_LISTENING = False


def rls_allows(*, role: str, allowed_client_ids: list[str], client_id: str) -> bool:
    """Mirror of sql/rls.sql. Partner and the migration role see every row."""
    if role in {"bypass", "partner"}:
        return True
    return client_id in set(allowed_client_ids)


def current_actor():
    return _ACTOR.get()


def activate(session: Session, actor) -> None:
    """Bind the request actor. On Postgres this overwrites the transaction GUCs."""
    _ACTOR.set(actor)
    bind = session.get_bind()
    if bind is None or bind.dialect.name != "postgresql":
        return
    connection = session.connection()
    _apply(connection, session, actor)


def _apply(connection: Connection, session: Session, actor) -> None:
    from app.security import allowed_client_ids

    connection.execute(text("SELECT set_config('firmops.role', 'bypass', true)"))
    if actor is None:
        connection.execute(text("SELECT set_config('firmops.allowed_client_ids', '', true)"))
        return
    role = "partner" if actor.role == "partner" else actor.role
    ids = [] if role == "partner" else allowed_client_ids(session, actor)
    connection.execute(text("SELECT set_config('firmops.role', :role, true)"), {"role": role})
    connection.execute(
        text("SELECT set_config('firmops.allowed_client_ids', :ids, true)"),
        {"ids": ",".join(ids)},
    )


def _after_begin(session, _transaction, connection) -> None:
    if connection.dialect.name != "postgresql":
        return
    actor = _ACTOR.get()
    if actor is None:
        connection.execute(text("SELECT set_config('firmops.role', 'bypass', true)"))
        connection.execute(text("SELECT set_config('firmops.allowed_client_ids', '', true)"))
        return
    _apply(connection, session, actor)


def install_rls(engine: Engine) -> None:
    global _LISTENING
    if not _LISTENING:
        event.listen(Session, "after_begin", _after_begin)
        _LISTENING = True
    if engine.dialect.name != "postgresql":
        return
    raw = (ROOT / "sql" / "rls.sql").read_text(encoding="utf-8")
    lines = [line for line in raw.splitlines() if not line.strip().startswith("--")]
    statements = [part.strip() for part in "\n".join(lines).split(";") if part.strip()]
    try:
        with engine.begin() as conn:
            for statement in statements:
                conn.execute(text(statement))
    except Exception:
        logger.warning("postgres row level security was not installed")
