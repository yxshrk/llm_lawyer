"""Audit trail helper (PRD §4.8).

Every decision point calls :func:`log_event` so the attorney can show how each
call was made. Two guarantees:

* **Append-only at the database.** Migration ``0012_audit_append_only``
  installs triggers that reject UPDATE, DELETE and TRUNCATE on
  ``audit_events``; the only permitted changes are the foreign-key actions
  Postgres itself performs (a deleted document nulls ``document_id``).
* **Atomic with the action it records.** The row is written in the caller's
  transaction, so an action and its audit entry commit or roll back together.

Failure policy is chosen per call site:

* ``required=True`` — *decisions of record* (accepting/rejecting a redaction,
  marking a challenge prepared). If the audit row can't be written the
  exception propagates and the caller's transaction is not committed: an
  unauditable decision is refused.
* ``required=False`` (default) — informational events (pipeline runs,
  uploads). The insert runs inside a SAVEPOINT, so a failure rolls back only
  the audit row and the primary operation still commits.
"""
from __future__ import annotations

import logging
import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from llm_lawyer.db.models import AuditEvent

logger = logging.getLogger(__name__)


async def log_event(
    session: AsyncSession,
    *,
    action: str,
    case_id: uuid.UUID | None = None,
    document_id: uuid.UUID | None = None,
    actor: str = "lawyer",
    target_type: str | None = None,
    target_id: str | None = None,
    summary: str | None = None,
    metadata: dict | None = None,
    required: bool = False,
) -> None:
    event = AuditEvent(
        case_id=case_id,
        document_id=document_id,
        actor=actor,
        action=action,
        target_type=target_type,
        target_id=str(target_id) if target_id is not None else None,
        summary=summary,
        event_metadata=metadata or {},
    )
    if required:
        session.add(event)
        await session.flush()
        return
    # Flush the caller's pending writes first, outside the savepoint, so their
    # errors surface as theirs rather than being swallowed as an audit failure.
    await session.flush()
    try:
        async with session.begin_nested():
            session.add(event)
    except Exception:
        logger.exception("audit log_event(%s) failed; primary operation continues", action)
