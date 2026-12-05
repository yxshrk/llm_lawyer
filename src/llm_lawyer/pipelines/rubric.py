"""The relevance rubric: what "relevant to this case" means, written down.

In discovery a document is relevant if it bears on a party's claim or defense
(FRCP 26(b)(1)). The Case Context Memo describes the matter in prose; the
rubric turns it into criteria a reviewer, human or model, can apply to one
document at a time, and a lawyer can sign off on:

* ``issues``: one per claim, defense or disputed fact, each saying what a
  document must show to be relevant to it, plus the terms that tend to
  signal it;
* ``key_people``: names and identifiers (email addresses, usernames);
* ``date_from`` / ``date_to``: the period the dispute centres on;
* ``key_terms``: case-wide vocabulary (code names, products, amounts);
* ``not_relevant``: categories the lawyer has ruled out, so a reviewer does
  not stretch to call them relevant because a key person appears.

The model drafts a rubric from the memo (:func:`parse_rubric_draft`), and the
lawyer edits and saves it. Every relevance decision records which saved
version it was made under.
"""
from __future__ import annotations

import re
from datetime import date
from typing import Annotated, Any

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

from llm_lawyer.llm.structured import extract_json

MAX_ISSUES = 25


def _dedupe(values: list[str]) -> list[str]:
    """Drop case-insensitive repeats, keeping first spelling and order."""
    seen: set[str] = set()
    out: list[str] = []
    for v in values:
        key = v.casefold()
        if key not in seen:
            seen.add(key)
            out.append(v)
    return out


# Field types: a search term or identifier, a de-duplicated list of them,
# and a one-line "not relevant" category.
Term = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
Terms = Annotated[list[Term], AfterValidator(_dedupe)]
Note = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]


class Issue(BaseModel):
    """One claim, defense or disputed fact a document can be relevant to."""

    model_config = ConfigDict(str_strip_whitespace=True)

    # Short stable id ("I1", "I2"…) that decisions refer to. Never reused for a
    # different issue in a later version (see next_issue_number).
    id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,16}$")
    title: str = Field(min_length=1, max_length=200)
    # What a document must show or discuss to be relevant to this issue.
    description: str = Field(default="", max_length=2000)
    # Words that tend to signal the issue; also searched for (rag/signals.py).
    key_terms: Terms = Field(default_factory=list, max_length=30)


class Person(BaseModel):
    """A key person, matched against email headers (rag/signals.py)."""

    model_config = ConfigDict(str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=200)
    identifiers: Terms = Field(default_factory=list, max_length=10)  # emails, usernames
    role: str | None = Field(default=None, max_length=200)


class Rubric(BaseModel):
    """The whole rubric, as saved by the lawyer (one version)."""

    model_config = ConfigDict(str_strip_whitespace=True)

    issues: list[Issue] = Field(min_length=1, max_length=MAX_ISSUES)
    key_people: list[Person] = Field(default_factory=list, max_length=50)
    date_from: date | None = None
    date_to: date | None = None
    key_terms: Terms = Field(default_factory=list, max_length=50)
    not_relevant: list[Note] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def _consistent(self) -> Rubric:
        """Checks that span fields: unique issue ids, a date range in order."""
        ids = [i.id for i in self.issues]
        if len(set(ids)) != len(ids):
            raise ValueError("issue ids must be unique")
        if self.date_from and self.date_to and self.date_from > self.date_to:
            raise ValueError("date_from is after date_to")
        return self


class RubricDraftError(ValueError):
    """The model's draft had no usable issues."""


# Lenient readers for the model's draft: they return something usable or
# nothing, and never raise.


def _strings(value: Any, *, limit: int, max_len: int = 120) -> list[str]:
    """A list of non-empty, de-duplicated strings (a bare string counts as one)."""
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    out = [str(v).strip()[:max_len] for v in value if isinstance(v, (str, int, float))]
    return _dedupe([v for v in out if v])[:limit]


def _text(value: Any, max_len: int) -> str:
    """A trimmed string, or "" for anything that isn't text or a number."""
    return str(value).strip()[:max_len] if isinstance(value, (str, int, float)) else ""


def _iso_date(value: Any) -> date | None:
    """A date from "YYYY-MM-DD" (a trailing time is ignored), else None."""
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value.strip()[:10])
    except ValueError:
        return None


def next_issue_number(used_ids: set[str] | list[str]) -> int:
    """The first ``I<n>`` number above every id already used. Ids are never
    reused: decisions made under an old version still name their issues."""
    numbers = [int(m.group(1)) for i in used_ids if (m := re.fullmatch(r"I(\d+)", i))]
    return max(numbers, default=0) + 1


def parse_rubric_draft(response_text: str, *, first_id: int = 1) -> Rubric:
    """Build a valid :class:`Rubric` from a model's JSON draft.

    Tolerant of the usual drift (``name`` for ``title``, a bare string where a
    list was asked for, malformed dates): bad items are dropped, not fatal.
    Issue ids are assigned here (``I<first_id>``, then up) rather than trusted
    from the model, so they are always unique, well-formed, and (given the
    right ``first_id``) never collide with ids an earlier version used. Raises
    :class:`RubricDraftError` only if no usable issue survives.
    """
    data = extract_json(response_text)
    if isinstance(data, dict) and isinstance(data.get("rubric"), dict):
        data = data["rubric"]  # some models wrap the object: {"rubric": {...}}
    if not isinstance(data, dict):
        raise RubricDraftError("draft is not a JSON object")

    # Issues: every one needs a title; ids are numbered here, in order.
    issues: list[Issue] = []
    for item in data.get("issues") or []:
        if not isinstance(item, dict):
            continue
        title = _text(item.get("title") or item.get("name"), 200)
        if not title:
            continue
        issues.append(
            Issue(
                id=f"I{first_id + len(issues)}",
                title=title,
                description=_text(item.get("description"), 2000),
                key_terms=_strings(item.get("key_terms"), limit=30),
            )
        )
        if len(issues) == MAX_ISSUES:
            break
    if not issues:
        raise RubricDraftError("draft has no issues")

    # People: a bare name is accepted; identifiers may come under other keys.
    people: list[Person] = []
    for item in data.get("key_people") or []:
        if isinstance(item, str):
            item = {"name": item}
        if not isinstance(item, dict) or not _text(item.get("name"), 200):
            continue
        people.append(
            Person(
                name=_text(item["name"], 200),
                identifiers=_strings(
                    item.get("identifiers") or item.get("emails") or item.get("aliases"), limit=10
                ),
                role=_text(item.get("role"), 200) or None,
            )
        )

    date_from, date_to = _iso_date(data.get("date_from")), _iso_date(data.get("date_to"))
    if date_from and date_to and date_from > date_to:
        # Don't guess which end the model got wrong; the lawyer sets it.
        date_from = date_to = None

    return Rubric(
        issues=issues,
        key_people=people[:50],
        date_from=date_from,
        date_to=date_to,
        key_terms=_strings(data.get("key_terms"), limit=50),
        not_relevant=_strings(data.get("not_relevant"), limit=20, max_len=300),
    )


def render_rubric(rubric: Rubric) -> str:
    """The rubric as prompt text. Deterministic, so a system prompt built from
    it is byte-identical across every document in a run (prompt caching)."""
    lines = ["Issues (judge relevance against these, by id):"]
    for issue in rubric.issues:
        lines.append(f"[{issue.id}] {issue.title}")
        if issue.description:
            lines.append(f"    Relevant if: {issue.description}")
        if issue.key_terms:
            lines.append(f"    Signals: {', '.join(issue.key_terms)}")
    if rubric.key_people:
        lines.append("\nKey people:")
        for p in rubric.key_people:
            role = f" ({p.role})" if p.role else ""
            ids = f": {', '.join(p.identifiers)}" if p.identifiers else ""
            lines.append(f"- {p.name}{role}{ids}")
    if rubric.date_from or rubric.date_to:
        start = rubric.date_from.isoformat() if rubric.date_from else "open"
        end = rubric.date_to.isoformat() if rubric.date_to else "open"
        lines.append(f"\nKey date range: {start} to {end}")
    if rubric.key_terms:
        lines.append(f"\nCase terms: {', '.join(rubric.key_terms)}")
    if rubric.not_relevant:
        lines.append("\nNot relevant (unless the document also bears on an issue above):")
        lines.extend(f"- {n}" for n in rubric.not_relevant)
    return "\n".join(lines)
