"""Which database a question is answered from, decided by the server for every request.

Order: an administrator's requested database id, else the administrator's own current database.
Regular users never choose a connection: when exactly one active non-default database is explicitly
shared with them, it is used automatically. A regular user with no such assignment is denied instead
of being silently routed to the default database (``resolve_query_target`` lets such a user ask document-only questions).
Access and "is it active" are checked the same way for every source.

Origin: new (no previous file)
"""

from __future__ import annotations

from fastapi import HTTPException

from src.sql.knowledge.loaders import DEFAULT_DB_ID, validate_db_id


class NoDatabaseAssigned(HTTPException):
    """A regular user has no administrator-assigned database (still a 403 with the same message as before)."""

    def __init__(self) -> None:
        super().__init__(
            status_code=403,
            detail="No database has been assigned to your account. Ask an administrator for access.",
        )


def resolve_target_db(requested: str | None, user: str) -> str:
    from src.core.active_db import get_active_db
    from src.api.auth import is_admin_user
    from src.sql.registry import can_access_database, is_database_active, list_databases

    admin = is_admin_user(user)
    explicit = requested is not None
    # A regular user's database is an administrator-assigned workspace, not a
    # client-controlled setting.  Ignoring the old per-user active-db value is
    # important for accounts that used the selector before it was removed.
    if explicit and not admin:
        raise HTTPException(
            status_code=403,
            detail="Database selection is managed by an administrator.",
        )
    chosen = requested if explicit else (get_active_db(user) if admin else None)
    if chosen is None:
        # Regular users do not manage or choose database connections. When an
        # administrator has shared exactly one ready database, that grant is
        # the unambiguous routing instruction for this user.
        if not admin:
            assigned = [
                str(db.get("id"))
                for db in list_databases()
                if db.get("id") != DEFAULT_DB_ID
                # A wildcard makes a database available but is not an
                # administrator's assignment of it as this user's workspace.
                # Auto-routing is deliberately limited to explicit grants.
                and user in (db.get("allowed_users") or [])
                and can_access_database(str(db.get("id") or ""), user)
            ]
            if len(assigned) > 1:
                raise HTTPException(
                    status_code=409,
                    detail="More than one database is shared with your account. Ask an administrator to assign one default database.",
                )
            if len(assigned) == 1:
                target = assigned[0]
                if not is_database_active(target):
                    raise HTTPException(
                        status_code=409,
                        detail="Your assigned database is not active yet. An admin must sync its schema first.",
                    )
                return target
            raise NoDatabaseAssigned()
        return DEFAULT_DB_ID

    try:
        validate_db_id(chosen)
    except ValueError as e:
        if explicit:
            raise HTTPException(status_code=400, detail=str(e))
        raise HTTPException(status_code=409, detail="Your selected database is no longer valid. Choose another database.")
    target = chosen.strip()

    if not can_access_database(target, user):
        if explicit:
            raise HTTPException(status_code=403, detail="Access denied to this database")
        raise HTTPException(
            status_code=409,
            detail=f"Your selected database {target!r} is not available to you any more. Choose another database.",
        )
    if not is_database_active(target):
        if explicit:
            raise HTTPException(
                status_code=409,
                detail="This database is not active yet. An admin must sync its schema first.",
            )
        raise HTTPException(
            status_code=409,
            detail=f"Your selected database {target!r} is not active yet. An admin must sync its schema first.",
        )
    return target


def resolve_query_target(requested: str | None, user: str, mode: str = "auto") -> tuple[str | None, str, str]:
    """Decide what a question may use: ``(database to report, database id for the pipeline, mode to run)``.

    Same rules as ``resolve_target_db``, with one difference: a regular user who has no assigned database is not refused.
    Their question is answered from documents only (mode ``"rag"``): no SQL runs and no database is queried, and the
    reported database is ``None``. The default database id is passed only because the pipeline needs some id to be built;
    with mode ``"rag"`` it is never used to run SQL. Every other refusal (a regular user choosing a database, an inactive
    or ambiguous database, ...) still raises exactly as ``resolve_target_db`` does.
    """
    try:
        target = resolve_target_db(requested, user)
    except NoDatabaseAssigned:
        return None, DEFAULT_DB_ID, "rag"
    return target, target, mode
