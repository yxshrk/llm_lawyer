"""Cheap per-document relevance signals, used to order and hint, never to decide.

Before the reviewer reads anything, each document gets:

* **issue similarity**: for each rubric issue, the best-matching chunk's
  cosine similarity, taking the maximum rather than an average so a
  one-paragraph mention in a long document still counts. Each issue is
  embedded with the model that embedded the document's chunks.
* **case terms**: which rubric terms appear in the text (Postgres full-text
  search on the weighted ``chunks.ts`` column, phrase-aware).
* **people**: which key people appear in the email header, as sender or
  recipient.
* **date**: whether the email was sent inside the rubric's date range.

These do two jobs. They order the review queue (:attr:`Signals.priority`),
so the likeliest-relevant documents are decided first. And the factual ones
(terms, people, date) are passed to the reviewer as hints that point it at
where to look. Similarity is deliberately not shown to the reviewer: it is a
score, not a fact, and a document is never labelled by threshold again.
Signals are best-effort: if embeddings are unavailable the other signals
still apply, and review goes ahead either way.
"""
from __future__ import annotations

import logging
import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import any_, bindparam, func, select, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.types import Text

from llm_lawyer.db.models import Chunk, Document, Email
from llm_lawyer.db.relevance import uuid_array
from llm_lawyer.pipelines.rubric import Issue, Person, Rubric
from llm_lawyer.rag.embeddings import embed_queries

logger = logging.getLogger(__name__)

MAX_TERMS = 100


@dataclass
class Signals:
    issue_similarity: dict[str, float] = field(default_factory=dict)
    terms: list[str] = field(default_factory=list)
    people: list[str] = field(default_factory=list)  # "Eugene Belford (sender)"
    sent_at: datetime | None = None
    in_date_range: bool | None = None

    @property
    def priority(self) -> float:
        """Queue order only (higher first). A heuristic, never a threshold:
        best issue similarity plus small bumps for each factual signal."""
        best = max(self.issue_similarity.values(), default=0.0)
        return (
            best
            + 0.05 * min(len(self.terms), 6)
            + (0.1 if self.people else 0.0)
            + (0.1 if self.in_date_range else 0.0)
        )

    def hints(self) -> str:
        """The factual signals, as plain lines for the reviewer."""
        lines = []
        if self.terms:
            lines.append(f"Case terms found by search: {', '.join(self.terms)}")
        if self.people:
            lines.append(f"Key people in the header: {', '.join(self.people)}")
        if self.sent_at is not None and self.in_date_range is not None:
            where = "inside" if self.in_date_range else "outside"
            lines.append(f"Sent {self.sent_at.date().isoformat()}, {where} the key date range")
        return "\n".join(lines)

    def as_dict(self) -> dict[str, Any]:
        return {
            "issue_similarity": {k: round(v, 4) for k, v in self.issue_similarity.items()},
            "terms": self.terms,
            "people": self.people,
            "sent_at": self.sent_at.isoformat() if self.sent_at else None,
            "in_date_range": self.in_date_range,
            "priority": round(self.priority, 4),
        }


def _mentions(token: str, text: str) -> bool:
    """Whole-token, case-insensitive: "belford" matches "Belford <…>" and
    "belford@x.com" but not "ebelford@x.com"."""
    return re.search(rf"(?<![\w.]){re.escape(token)}(?!\w)", text, re.IGNORECASE) is not None


def match_people(people: Sequence[Person], sender: str | None, recipients: str | None) -> list[str]:
    found = []
    for person in people:
        tokens = [person.name, *person.identifiers]
        if sender and any(_mentions(t, sender) for t in tokens):
            found.append(f"{person.name} (sender)")
        elif recipients and any(_mentions(t, recipients) for t in tokens):
            found.append(f"{person.name} (recipient)")
    return found


def in_date_range(rubric: Rubric, sent_at: datetime | None) -> bool | None:
    if sent_at is None or (rubric.date_from is None and rubric.date_to is None):
        return None
    day = sent_at.date()
    return (rubric.date_from is None or day >= rubric.date_from) and (
        rubric.date_to is None or day <= rubric.date_to
    )


def rubric_terms(rubric: Rubric) -> list[str]:
    seen: set[str] = set()
    out = []
    for term in [*rubric.key_terms, *(t for i in rubric.issues for t in i.key_terms)]:
        if term.casefold() not in seen:
            seen.add(term.casefold())
            out.append(term)
    return out[:MAX_TERMS]


def issue_query(issue: Issue) -> str:
    parts = [issue.title, issue.description, ", ".join(issue.key_terms)]
    return ". ".join(p for p in parts if p)


_TERM_HITS = text(
    "SELECT DISTINCT c.document_id, t.term "
    "FROM chunks c JOIN unnest(:terms) AS t(term) "
    "ON c.ts @@ phraseto_tsquery('english', t.term) "
    "WHERE c.document_id = ANY(:ids)"
).bindparams(
    bindparam("terms", type_=ARRAY(Text)),
    bindparam("ids", type_=ARRAY(PG_UUID(as_uuid=True))),
)


async def gather_signals(
    session: AsyncSession, doc_ids: Sequence[uuid.UUID], rubric: Rubric
) -> dict[uuid.UUID, Signals]:
    """Signals for every document in ``doc_ids``, in a handful of queries
    (one for headers, one for all terms, one per issue per embedding model)."""
    signals = {d: Signals() for d in doc_ids}
    if not doc_ids:
        return signals

    # Email headers: people and date.
    headers = await session.execute(
        select(Document.id, Email.from_addr, Email.to_addrs, Email.timestamp)
        .join(Email, Document.email_id == Email.id)
        .where(Document.id == any_(uuid_array(doc_ids)))
    )
    for doc_id, sender, recipients, sent_at in headers:
        sig = signals[doc_id]
        sig.people = match_people(rubric.key_people, sender, recipients)
        sig.sent_at = sent_at
        sig.in_date_range = in_date_range(rubric, sent_at)

    # Case terms: one full-text query for every term at once.
    terms = rubric_terms(rubric)
    if terms:
        order = {t: i for i, t in enumerate(terms)}
        hits = await session.execute(_TERM_HITS, {"terms": terms, "ids": list(doc_ids)})
        for doc_id, term in hits:
            signals[doc_id].terms.append(term)
        for sig in signals.values():
            sig.terms.sort(key=order.__getitem__)

    # Issue similarity, per embedding model in use.
    models = (
        await session.execute(
            select(Chunk.embedding_model)
            .where(Chunk.document_id == any_(uuid_array(doc_ids)), Chunk.embedding.is_not(None))
            .distinct()
        )
    ).scalars().all()
    queries = [issue_query(i) for i in rubric.issues]
    for model in filter(None, models):
        try:
            vectors = (await embed_queries(queries, model=model)).vectors
        except Exception as e:  # best-effort: review goes ahead without similarity
            logger.warning("relevance signals: no issue similarity for %s chunks: %s", model, e)
            continue
        for issue, vector in zip(rubric.issues, vectors, strict=True):
            similarity = func.max(1 - Chunk.embedding.cosine_distance(vector))
            rows = await session.execute(
                select(Chunk.document_id, similarity)
                .where(
                    Chunk.document_id == any_(uuid_array(doc_ids)),
                    Chunk.embedding_model == model,
                )
                .group_by(Chunk.document_id)
            )
            for doc_id, value in rows:
                signals[doc_id].issue_similarity[issue.id] = float(value)
    return signals
