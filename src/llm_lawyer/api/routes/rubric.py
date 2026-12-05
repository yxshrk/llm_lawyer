"""The relevance rubric: drafted by the model, edited and saved by the lawyer.

``POST /draft`` returns a proposal and saves nothing. ``PUT`` saves a new
version; earlier versions are kept so a relevance decision can always be
traced to the criteria it was made under.
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from llm_lawyer import audit
from llm_lawyer.db.models import Case, RelevanceRubric
from llm_lawyer.db.relevance import latest_rubric
from llm_lawyer.db.session import SessionDep
from llm_lawyer.llm import client as llm_client
from llm_lawyer.llm import prompts as PROMPTS
from llm_lawyer.pipelines.rubric import (
    Rubric,
    RubricDraftError,
    next_issue_number,
    parse_rubric_draft,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/cases/{case_id}/rubric", tags=["relevance"])


class RubricOut(BaseModel):
    """A saved version, or an unsaved draft (``id`` and ``version`` null)."""

    id: uuid.UUID | None = None
    version: int | None = None
    created_by: str | None = None
    created_at: datetime | None = None
    rubric: Rubric
    # Every issue id any saved version has used. New issues must not reuse
    # one, or old decisions would point at a different issue.
    used_issue_ids: list[str] = []

    @classmethod
    def of(cls, row: RelevanceRubric, used_issue_ids: set[str]) -> RubricOut:
        return cls(
            id=row.id,
            version=row.version,
            created_by=row.created_by,
            created_at=row.created_at,
            rubric=Rubric.model_validate(row.content),
            used_issue_ids=sorted(used_issue_ids),
        )


async def _used_issue_ids(session: AsyncSession, case_id: uuid.UUID) -> set[str]:
    rows = await session.execute(
        select(RelevanceRubric.content).where(RelevanceRubric.case_id == case_id)
    )
    return {i["id"] for content in rows.scalars() for i in content.get("issues", [])}


async def _require_case(session: AsyncSession, case_id: uuid.UUID) -> None:
    if await session.get(Case, case_id) is None:
        raise HTTPException(404, "Case not found")


@router.get("", response_model=RubricOut)
async def get_rubric(case_id: uuid.UUID, session: SessionDep) -> RubricOut:
    row = await latest_rubric(session, case_id)
    if row is None:
        raise HTTPException(404, "No relevance rubric saved for this case")
    return RubricOut.of(row, await _used_issue_ids(session, case_id))


@router.put("", response_model=RubricOut)
async def save_rubric(case_id: uuid.UUID, body: Rubric, session: SessionDep) -> RubricOut:
    await _require_case(session, case_id)
    # Serialise concurrent saves on the case row; the unique (case_id,
    # version) constraint is the backstop.
    await session.execute(select(Case.id).where(Case.id == case_id).with_for_update())
    current = (
        await session.execute(
            select(func.max(RelevanceRubric.version)).where(RelevanceRubric.case_id == case_id)
        )
    ).scalar_one()
    row = RelevanceRubric(
        case_id=case_id,
        version=(current or 0) + 1,
        content=body.model_dump(mode="json"),
        created_by="lawyer",
    )
    session.add(row)
    await session.flush()
    await audit.log_event(
        session,
        action="rubric_saved",
        case_id=case_id,
        target_type="relevance_rubric",
        target_id=str(row.id),
        summary=f"relevance rubric v{row.version}: {len(body.issues)} issues",
        metadata={"version": row.version, "issues": [i.id for i in body.issues]},
        required=True,
    )
    await session.commit()
    await session.refresh(row)
    return RubricOut.of(row, await _used_issue_ids(session, case_id))


@router.post("/draft", response_model=RubricOut)
async def draft_rubric(case_id: uuid.UUID, session: SessionDep) -> RubricOut:
    await _require_case(session, case_id)
    memory = await PROMPTS.load_memory_context(session, case_id)
    if all(v == "(none)" for v in memory.values()):
        raise HTTPException(422, "Fill in the Case Context Memo before drafting a rubric")
    if not llm_client.configured_providers():
        raise HTTPException(503, "No LLM provider is configured")

    try:
        result = await llm_client.chat_completion(
            [
                {"role": "system", "content": PROMPTS.render(PROMPTS.RUBRIC_DRAFT_SYSTEM, memory)},
                {"role": "user", "content": "Draft the relevance rubric."},
            ],
            task="structured",
            json_mode=True,
        )
    except Exception as e:
        logger.warning("rubric draft failed: %s", e)
        raise HTTPException(503, f"LLM unavailable: {type(e).__name__}") from e

    used = await _used_issue_ids(session, case_id)
    try:
        rubric = parse_rubric_draft(result.text, first_id=next_issue_number(used))
    except RubricDraftError as e:
        raise HTTPException(502, f"The model's draft was unusable: {e}") from e

    await audit.log_event(
        session,
        action="rubric_drafted",
        case_id=case_id,
        actor="ai",
        summary=f"drafted {len(rubric.issues)} issues ({result.provider}/{result.model})",
        metadata={"provider": result.provider, "model": result.model},
    )
    await session.commit()
    return RubricOut(rubric=rubric, used_issue_ids=sorted(used))
