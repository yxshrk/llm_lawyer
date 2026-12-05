"""Relevance-review queries shared by several routes."""
from __future__ import annotations

import uuid
from collections.abc import Sequence

from sqlalchemy import BindParameter, literal, or_, select
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession

from llm_lawyer.db.models import Document, RelevanceRubric

# A document the AI may (re)decide: anything a lawyer hasn't.
NOT_LAWYER_DECIDED = or_(
    Document.relevancy_source.is_(None), Document.relevancy_source != "lawyer"
)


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


async def lawyer_precedents(session: AsyncSession, case_id: uuid.UUID, limit: int = 5) -> str:
    """Recent lawyer decisions that differ from what the AI said, as prompt
    text. Titles are document metadata (untrusted), so they are flattened and
    truncated; the reasons are the lawyer's own words."""
    rows = await session.execute(
        select(Document.title, Document.relevancy_ai_label, Document.relevancy_label,
               Document.relevancy_reasoning)
        .where(
            Document.case_id == case_id,
            Document.production_type == "own",
            Document.relevancy_source == "lawyer",
            Document.relevancy_ai_label.is_not(None),
            Document.relevancy_ai_label != Document.relevancy_label,
        )
        .order_by(Document.relevancy_classified_at.desc())
        .limit(limit)
    )
    names = {"uncertain": "needs review", "irrelevant": "not relevant", "relevant": "relevant"}
    lines = []
    for title, ai_label, label, reason in rows:
        safe_title = " ".join(title.split())[:120].replace('"', "'")
        line = f'- "{safe_title}": reviewer said {names[ai_label]}; lawyer decided {names[label]}.'
        if reason:
            line += f" Lawyer's reason: {' '.join(reason.split())[:300]}"
        lines.append(line)
    return "\n".join(lines) or "(none yet)"
