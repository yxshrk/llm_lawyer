"""Relevance-review queries shared by several routes."""
from __future__ import annotations

import uuid
from collections.abc import Sequence

from sqlalchemy import BindParameter, literal, select
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession

from llm_lawyer.db.models import Document, RelevanceRubric


def uuid_array(ids: Sequence[uuid.UUID]) -> BindParameter:
    """One array parameter for ``col == any_(...)``: unlike an IN list it has
    no bind-parameter limit, whatever the size of the case."""
    return literal(list(ids), ARRAY(PG_UUID(as_uuid=True)))


async def latest_rubric(session: AsyncSession, case_id: uuid.UUID) -> RelevanceRubric | None:
    return (
        await session.execute(
            select(RelevanceRubric)
            .where(RelevanceRubric.case_id == case_id)
            .order_by(RelevanceRubric.version.desc())
            .limit(1)
        )
    ).scalar_one_or_none()


async def relevant_families(session: AsyncSession, case_id: uuid.UUID) -> set[uuid.UUID]:
    """Emails (family parents) with at least one relevant own-production member.

    Families are produced whole: an email and its attachments go out together
    if any of them is relevant. This is computed, not stored, so it can't go
    stale when a member's decision changes.
    """
    rows = await session.execute(
        select(Document.email_id)
        .where(
            Document.case_id == case_id,
            Document.production_type == "own",
            Document.email_id.is_not(None),
            Document.relevancy_label == "relevant",
        )
        .distinct()
    )
    return set(rows.scalars())
