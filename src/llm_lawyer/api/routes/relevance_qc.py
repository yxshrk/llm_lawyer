"""Lawyer decisions on relevance, and measuring the AI review against them.

* ``PATCH /documents/{id}/relevancy``: a lawyer decides a document. The
  decision is final for the AI (never re-reviewed), is copied to the
  document's exact duplicates, and keeps what the AI had said
  (``relevancy_ai_label``) so the review can be measured.
* ``POST /cases/{id}/relevancy/samples``: draw a simple random sample of the
  AI's "relevant" or "not relevant" pile for a lawyer to check.
* ``GET /cases/{id}/relevancy/metrics``: precision, elusion and estimated
  recall from the latest sample of each pile (see ``pipelines/metrics.py``),
  plus agreement on every document a lawyer has decided.

A *pile* is the documents the AI gave one label under the current rubric.
Samples drawn under an older rubric are reported as stale and not used, and
recall is withheld while documents still await the AI or a lawyer: they
aren't produced, so they can't be counted as found, and nothing is known
yet about how many of them are relevant.
"""
from __future__ import annotations

import random
import uuid
from collections import Counter
from datetime import UTC, datetime
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import and_, any_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from llm_lawyer import audit
from llm_lawyer.db.models import Case, Document, RelevanceSample
from llm_lawyer.db.relevance import NOT_LAWYER_DECIDED, latest_rubric, uuid_array
from llm_lawyer.db.session import SessionDep
from llm_lawyer.pipelines.metrics import Proportion, estimate_recall
from llm_lawyer.pipelines.rubric import Rubric

router = APIRouter(tags=["relevance"])

Stratum = Literal["relevant", "irrelevant"]


# --------------------------------------------------------------------------
# Lawyer decisions
# --------------------------------------------------------------------------
class DecisionIn(BaseModel):
    # A lawyer's decision is final, so "needs review" isn't an option.
    label: Literal["relevant", "irrelevant"]
    reason: str | None = Field(default=None, max_length=2000)
    issues: list[str] = Field(default_factory=list, max_length=25)


class DecisionOut(BaseModel):
    document_id: uuid.UUID
    label: str
    ai_label: str | None
    issues: list[str]
    reasoning: str | None
    duplicates_updated: list[uuid.UUID]


@router.patch("/documents/{document_id}/relevancy", response_model=DecisionOut)
async def decide_relevance(
    document_id: uuid.UUID, body: DecisionIn, session: SessionDep
) -> DecisionOut:
    """Record a lawyer's relevance decision on one of our documents."""
    doc = await session.get(Document, document_id)
    if doc is None:
        raise HTTPException(404, "Document not found")
    if doc.production_type != "own":
        raise HTTPException(409, "Relevance is decided for our own production only")

    # Issues the lawyer names must be in the current rubric.
    rubric_row = await latest_rubric(session, doc.case_id)
    known = [i.id for i in Rubric.model_validate(rubric_row.content).issues] if rubric_row else []
    unknown = sorted(set(body.issues) - set(known))
    if unknown:
        raise HTTPException(422, f"Not issues in the current rubric: {', '.join(unknown)}")
    if body.label == "irrelevant" and body.issues:
        raise HTTPException(422, "A document that is not relevant bears on no issue")

    previous = (doc.relevancy_label, doc.relevancy_source)  # for the audit trail
    agrees = body.label == doc.relevancy_label  # confirming, rather than overruling
    issues = [i for i in known if i in body.issues]
    if body.label == "relevant" and not issues and agrees:
        issues = list(doc.relevancy_issues or [])  # confirming: keep the AI's issues
    # Confirming the AI keeps its reasoning and quotes; overruling it drops them.
    reasoning = body.reason or (doc.relevancy_reasoning if agrees else None)
    evidence = (doc.relevancy_evidence or []) if agrees and body.label == "relevant" else []

    # relevancy_ai_label is deliberately left alone: it is what the AI said,
    # and comparing it with the lawyer's label is how the review is measured.
    def apply(target: Document, *, source: str, basis: uuid.UUID | None) -> None:
        """Write the decision onto a document (the one decided, or a duplicate)."""
        target.relevancy_label = body.label
        target.relevancy_score = None  # the AI's confidence was in its own label
        target.relevancy_source = source
        target.relevancy_issues = issues
        target.relevancy_evidence = evidence
        target.relevancy_reasoning = reasoning
        target.relevancy_basis_id = basis
        target.relevancy_rubric_id = rubric_row.id if rubric_row else None
        target.relevancy_classified_at = datetime.now(UTC)

    apply(doc, source="lawyer", basis=None)
    await audit.log_event(
        session,
        action="relevancy_decided",
        case_id=doc.case_id,
        document_id=doc.id,
        summary=f"{body.label} (was {previous[0] or 'not reviewed'})",
        metadata={
            "label": body.label,
            "previous_label": previous[0],
            "previous_source": previous[1],
            "ai_label": doc.relevancy_ai_label,
            "issues": issues,
            "reason": body.reason,
            "rubric_version": rubric_row.version if rubric_row else None,
        },
        required=True,  # fail closed: an unaudited decision is not saved
    )

    # Exact duplicates follow the lawyer, unless a lawyer decided them too.
    updated: list[uuid.UUID] = []
    if doc.sha256:
        duplicates = (
            await session.execute(
                select(Document).where(
                    Document.case_id == doc.case_id,
                    Document.production_type == "own",
                    Document.sha256 == doc.sha256,
                    Document.id != doc.id,
                    NOT_LAWYER_DECIDED,
                )
            )
        ).scalars().all()
        for dup in duplicates:
            apply(dup, source="duplicate", basis=doc.id)
            await audit.log_event(
                session,
                action="relevancy_decided",
                case_id=doc.case_id,
                document_id=dup.id,
                summary=f"{body.label} · follows the lawyer's decision on exact duplicate {doc.title}",
                metadata={"label": body.label, "duplicate_of": str(doc.id)},
                required=True,
            )
            updated.append(dup.id)

    await session.commit()
    return DecisionOut(
        document_id=doc.id,
        label=body.label,
        ai_label=doc.relevancy_ai_label,
        issues=issues,
        reasoning=reasoning,
        duplicates_updated=updated,
    )


# --------------------------------------------------------------------------
# Samples
# --------------------------------------------------------------------------
class SampleIn(BaseModel):
    stratum: Stratum
    size: int = Field(default=20, ge=1, le=500)
    seed: int | None = None  # for a reproducible draw


class SampleDoc(BaseModel):
    id: uuid.UUID
    title: str
    ai_label: str | None
    label: str | None
    source: str | None
    # Still in the pile it was drawn from (same AI label, current rubric).
    # A document the AI has since relabelled no longer speaks for that pile.
    in_pile: bool

    @property
    def checked(self) -> bool:
        return self.in_pile and self.source == "lawyer"


class SampleOut(BaseModel):
    id: uuid.UUID
    stratum: str
    population: int
    created_at: datetime
    # Drawn under an older rubric version: it describes piles that no longer
    # exist, so it isn't used for estimates.
    stale: bool
    documents: list[SampleDoc]


def _pile(case_id: uuid.UUID, rubric_id: uuid.UUID, stratum: str) -> tuple:
    """One AI pile: own documents the AI labelled ``stratum`` under the
    current rubric. Earlier labels (older rubrics, the old similarity pass)
    belong to no pile."""
    return (
        Document.case_id == case_id,
        Document.production_type == "own",
        Document.relevancy_rubric_id == rubric_id,
        Document.relevancy_ai_label == stratum,
    )


async def _sample_out(
    session: AsyncSession, sample: RelevanceSample, current_rubric_id: uuid.UUID | None
) -> SampleOut:
    ids = [uuid.UUID(i) for i in sample.document_ids]
    rows = (
        await session.execute(select(Document).where(Document.id == any_(uuid_array(ids))))
    ).scalars().all()
    by_id = {d.id: d for d in rows}
    return SampleOut(
        id=sample.id,
        stratum=sample.stratum,
        population=sample.population,
        created_at=sample.created_at,
        stale=sample.rubric_id is None or sample.rubric_id != current_rubric_id,
        documents=[  # deleted documents drop out of the sample
            SampleDoc(
                id=d.id,
                title=d.title,
                ai_label=d.relevancy_ai_label,
                label=d.relevancy_label,
                source=d.relevancy_source,
                in_pile=(d.relevancy_ai_label == sample.stratum
                         and d.relevancy_rubric_id == current_rubric_id),
            )
            for d in (by_id.get(i) for i in ids) if d is not None
        ],
    )


@router.post("/cases/{case_id}/relevancy/samples", response_model=SampleOut)
async def draw_sample(case_id: uuid.UUID, body: SampleIn, session: SessionDep) -> SampleOut:
    if await session.get(Case, case_id) is None:
        raise HTTPException(404, "Case not found")
    rubric_row = await latest_rubric(session, case_id)
    if rubric_row is None:
        raise HTTPException(409, "Save a relevance rubric and run the review first")
    population = list(
        (
            await session.execute(
                select(Document.id)
                .where(*_pile(case_id, rubric_row.id, body.stratum))
                .order_by(Document.id)  # a fixed order, so a seed reproduces the draw
            )
        ).scalars()
    )
    if not population:
        raise HTTPException(
            409, f"The AI has labelled no documents {body.stratum!r} under the current rubric"
        )
    rng = random.Random(body.seed) if body.seed is not None else random.SystemRandom()
    chosen = rng.sample(population, min(body.size, len(population)))
    sample = RelevanceSample(
        case_id=case_id,
        stratum=body.stratum,
        population=len(population),
        document_ids=[str(i) for i in chosen],
        rubric_id=rubric_row.id,
    )
    session.add(sample)
    await session.flush()
    await audit.log_event(
        session,
        action="relevancy_sample_drawn",
        case_id=case_id,
        target_type="relevance_sample",
        target_id=str(sample.id),
        summary=f"{len(chosen)} of {len(population)} AI-{body.stratum} documents",
        metadata={"stratum": body.stratum, "size": len(chosen), "population": len(population),
                  "seed": body.seed, "rubric_version": rubric_row.version},
    )
    await session.commit()
    await session.refresh(sample)
    return await _sample_out(session, sample, rubric_row.id)


# --------------------------------------------------------------------------
# Metrics
# --------------------------------------------------------------------------
class MetricsOut(BaseModel):
    counts: dict[str, int]
    precision: dict | None
    elusion: dict | None
    recall: dict | None
    # Why recall isn't reported yet, when it isn't.
    recall_note: str | None
    agreement: dict
    samples: list[SampleOut]


def _checked(sample: SampleOut) -> Proportion:
    """Lawyer-relevant share among the sampled documents a lawyer has checked."""
    checked = [d for d in sample.documents if d.checked]
    return Proportion(sum(d.label == "relevant" for d in checked), len(checked))


async def _count(session: AsyncSession, *where) -> int:
    stmt = select(func.count()).select_from(Document).where(*where)
    return (await session.execute(stmt)).scalar_one()


@router.get("/cases/{case_id}/relevancy/metrics", response_model=MetricsOut)
async def relevance_metrics(case_id: uuid.UUID, session: SessionDep) -> MetricsOut:
    if await session.get(Case, case_id) is None:
        raise HTTPException(404, "Case not found")
    own = (Document.case_id == case_id, Document.production_type == "own")
    rubric_row = await latest_rubric(session, case_id)
    rubric_id = rubric_row.id if rubric_row else None

    in_any_pile = and_(Document.relevancy_rubric_id == rubric_id,
                       Document.relevancy_ai_label.is_not(None))
    counts = {
        "ai_relevant": await _count(session, *_pile(case_id, rubric_id, "relevant")),
        "ai_uncertain": await _count(session, *_pile(case_id, rubric_id, "uncertain")),
        "ai_irrelevant": await _count(session, *_pile(case_id, rubric_id, "irrelevant")),
        # Not produced until someone decides them:
        "needs_lawyer": await _count(
            session, *_pile(case_id, rubric_id, "uncertain"), Document.relevancy_label == "uncertain"
        ),
        "awaiting_ai": await _count(
            session, *own, NOT_LAWYER_DECIDED,
            or_(Document.relevancy_rubric_id.is_(None), Document.relevancy_rubric_id != rubric_id),
        ),
        "lawyer_decided": await _count(session, *own, Document.relevancy_source == "lawyer"),
    }
    # Relevant for certain, without estimating: needs-review documents a
    # lawyer found relevant, and lawyer decisions outside the AI's piles.
    known_relevant = await _count(
        session, *_pile(case_id, rubric_id, "uncertain"), Document.relevancy_label == "relevant"
    ) + await _count(session, *own, Document.relevancy_label == "relevant", ~in_any_pile)

    samples: dict[str, SampleOut] = {}
    for stratum in ("relevant", "irrelevant"):
        latest = (
            await session.execute(
                select(RelevanceSample)
                .where(RelevanceSample.case_id == case_id, RelevanceSample.stratum == stratum)
                .order_by(RelevanceSample.created_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if latest is not None:
            samples[stratum] = await _sample_out(session, latest, rubric_id)

    def usable(stratum: str) -> Proportion | None:
        sample = samples.get(stratum)
        return None if sample is None or sample.stale else _checked(sample)

    precision, elusion = usable("relevant"), usable("irrelevant")
    unresolved = counts["needs_lawyer"] + counts["awaiting_ai"]
    recall, note = None, None
    if precision is None or elusion is None:
        note = "Needs a current sample of both piles, checked by a lawyer."
    elif unresolved:
        # Undecided documents aren't produced; until they are decided recall
        # can't be bounded honestly.
        note = f"{unresolved} document(s) still await the AI or a lawyer's decision."
    else:
        recall = estimate_recall(
            precision=precision,
            elusion=elusion,
            ai_relevant=counts["ai_relevant"],
            ai_irrelevant=counts["ai_irrelevant"],
            known_relevant=known_relevant,
        )
        if recall is None:
            note = "Not estimable yet: check more sampled documents."

    decided = (
        await session.execute(
            select(Document.relevancy_ai_label, Document.relevancy_label)
            .where(*own, Document.relevancy_source == "lawyer")
        )
    ).tuples().all()
    matrix: Counter[tuple[str, str]] = Counter(
        (ai, lawyer) for ai, lawyer in decided if ai is not None
    )

    def with_sample(p: Proportion | None, stratum: str) -> dict | None:
        if p is None:
            return None
        sample = samples[stratum]
        return {**p.as_dict(), "sample_id": str(sample.id), "sample_size": len(sample.documents)}

    return MetricsOut(
        counts=counts,
        precision=with_sample(precision, "relevant"),
        elusion=with_sample(elusion, "irrelevant"),
        recall=recall.as_dict() if recall else None,
        recall_note=note,
        agreement={
            # Every lawyer decision on an AI-reviewed document. Not a random
            # sample (lawyers open what they choose), so it describes, it
            # doesn't estimate.
            "decided": sum(matrix.values()),
            "agreed": sum(n for (ai, lawyer), n in matrix.items() if ai == lawyer),
            "matrix": [
                {"ai": ai, "lawyer": lawyer, "count": n} for (ai, lawyer), n in sorted(matrix.items())
            ],
        },
        samples=list(samples.values()),
    )
