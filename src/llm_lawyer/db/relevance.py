"""Relevance-review queries shared by several routes."""
from __future__ import annotations

import uuid
from collections.abc import Sequence

from sqlalchemy import BindParameter, ColumnElement, and_, exists, literal, or_, select
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from llm_lawyer.db.models import Document, RelevanceRubric

# A document the AI may (re)decide: anything a lawyer hasn't. The IS NULL arm
# matters: in SQL, NULL != 'lawyer' is NULL (not true), so never-reviewed
# documents would otherwise be excluded.
NOT_LAWYER_DECIDED = or_(
    Document.relevancy_source.is_(None), Document.relevancy_source != "lawyer"
)


def in_production() -> ColumnElement[bool]:
    """SQL predicate on ``Document``: an own document that goes out, i.e. is
    relevant or shares an email family with a relevant document. The query
    form of :func:`production_status`, for privilege logs and bulk runs."""
    sibling = aliased(Document)  # another member of the same email family
    family_relevant = exists().where(
        sibling.email_id == Document.email_id,
        sibling.production_type == "own",
        sibling.relevancy_label == "relevant",
    )
    return and_(
        Document.production_type == "own",
        or_(
            Document.relevancy_label == "relevant",
            and_(Document.email_id.is_not(None), family_relevant),
        ),
    )


def uuid_array(ids: Sequence[uuid.UUID]) -> BindParameter:
    """One array parameter for ``col == any_(...)``: unlike an IN list it has
    no bind-parameter limit, whatever the size of the case."""
    return literal(list(ids), ARRAY(PG_UUID(as_uuid=True)))


async def latest_rubric(session: AsyncSession, case_id: uuid.UUID) -> RelevanceRubric | None:
    """The case's current rubric: its highest saved version, or None."""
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
    """Recent lawyer decisions that overruled the AI, as prompt text.

    Only the lawyer's own words and the two labels go in. Document titles
    (email subjects, filenames) are untrusted and this text sits in the
    system prompt of every review in the run, so they are left out.
    Overrulings without a reason teach nothing and are skipped.
    """
    rows = await session.execute(
        select(Document.relevancy_ai_label, Document.relevancy_label, Document.relevancy_reasoning)
        .where(
            Document.case_id == case_id,
            Document.production_type == "own",
            Document.relevancy_source == "lawyer",
            Document.relevancy_ai_label.is_not(None),
            Document.relevancy_ai_label != Document.relevancy_label,
            Document.relevancy_reasoning.is_not(None),
        )
        .order_by(Document.relevancy_classified_at.desc())
        .limit(limit)
    )
    names = {"uncertain": "needs review", "irrelevant": "not relevant", "relevant": "relevant"}
    lines = [
        f"- Reviewer said {names[ai_label]}; lawyer decided {names[label]}. "
        f"Lawyer's reason: {' '.join(reason.split())[:300]}"
        for ai_label, label, reason in rows
    ]
    return "\n".join(lines) or "(none yet)"


async def production_status(session: AsyncSession, doc: Document) -> tuple[bool, str | None]:
    """Whether an own-production document goes out (and so gets redaction
    review), with the reason when it doesn't.

    Relevance comes first in review: only relevant documents, and the
    members of a family with a relevant document, are produced. Everything
    else is either decided not relevant or still waiting on a decision.
    """
    if doc.relevancy_label == "relevant":
        return True, None
    if doc.email_id is not None:
        sibling_relevant = (
            await session.execute(
                select(Document.id)
                .where(
                    Document.email_id == doc.email_id,
                    Document.production_type == "own",
                    Document.relevancy_label == "relevant",
                )
                .limit(1)
            )
        ).first()
        if sibling_relevant:
            return True, None
    if doc.relevancy_label is None:
        return False, "Review this document for relevance first; only relevant documents are redacted."
    if doc.relevancy_label == "uncertain":
        return False, "A lawyer must decide this document's relevance first (the AI marked it needs review)."
    return False, (
        "Marked not relevant, so it is not produced and needs no redactions. "
        "A lawyer can overrule that."
    )
