"""Relevance rubric: tolerant parsing of the model's draft, strict saving."""
from __future__ import annotations

import json
from datetime import date

import pytest
from pydantic import ValidationError

from llm_lawyer.pipelines.rubric import (
    Issue,
    Rubric,
    RubricDraftError,
    parse_rubric_draft,
    render_rubric,
)

DRAFT = {
    "issues": [
        {"title": "Diversion of $25.1M", "description": "Moves or hides company funds.",
         "key_terms": ["Da Vinci", "da vinci", "transfer"]},
        {"name": "Computer intrusion", "key_terms": "worm"},  # name + bare string
        {"description": "no title, dropped"},
        "not an object",
    ],
    "key_people": [
        {"name": "Eugene Belford", "emails": ["ebelford@ellingson.com"], "role": "CSO"},
        "Margo Wallace",
        {"role": "nameless, dropped"},
    ],
    "date_from": "1995-10-15",
    "date_to": "1995-10-25T00:00:00Z",
    "key_terms": ["Gibson", "Gibson"],
    "not_relevant": ["Personal travel and social plans"],
}


def test_draft_is_normalised_into_a_valid_rubric():
    rubric = parse_rubric_draft("```json\n" + json.dumps(DRAFT) + "\n```")
    assert [(i.id, i.title) for i in rubric.issues] == [
        ("I1", "Diversion of $25.1M"),
        ("I2", "Computer intrusion"),
    ]
    assert rubric.issues[0].key_terms == ["Da Vinci", "transfer"]  # case-insensitive dedupe
    assert rubric.issues[1].key_terms == ["worm"]
    assert [p.name for p in rubric.key_people] == ["Eugene Belford", "Margo Wallace"]
    assert rubric.key_people[0].identifiers == ["ebelford@ellingson.com"]
    assert (rubric.date_from, rubric.date_to) == (date(1995, 10, 15), date(1995, 10, 25))
    assert rubric.key_terms == ["Gibson"]


def test_model_supplied_issue_ids_are_not_trusted():
    draft = {"issues": [{"id": "dup", "title": "A"}, {"id": "dup", "title": "B"}]}
    assert [i.id for i in parse_rubric_draft(json.dumps(draft)).issues] == ["I1", "I2"]


def test_inverted_or_malformed_dates_are_left_for_the_lawyer():
    inverted = {"issues": [{"title": "A"}], "date_from": "1995-12-01", "date_to": "1995-10-01"}
    r = parse_rubric_draft(json.dumps(inverted))
    assert r.date_from is None and r.date_to is None
    garbled = {"issues": [{"title": "A"}], "date_from": "mid-October 1995"}
    assert parse_rubric_draft(json.dumps(garbled)).date_from is None


def test_wrapped_draft_is_accepted():
    assert parse_rubric_draft(json.dumps({"rubric": {"issues": [{"title": "A"}]}})).issues


@pytest.mark.parametrize("text", ["no json", "[]", json.dumps({"issues": [{"description": "x"}]})])
def test_draft_without_usable_issues_is_an_error(text):
    with pytest.raises(RubricDraftError):
        parse_rubric_draft(text)


def test_saved_rubric_rejects_duplicate_ids_and_inverted_dates():
    with pytest.raises(ValidationError, match="unique"):
        Rubric(issues=[Issue(id="I1", title="A"), Issue(id="I1", title="B")])
    with pytest.raises(ValidationError, match="after"):
        Rubric(issues=[Issue(id="I1", title="A")], date_from="1995-10-25", date_to="1995-10-15")
    with pytest.raises(ValidationError):
        Rubric(issues=[])
    with pytest.raises(ValidationError):
        Issue(id="has space", title="A")


def test_render_is_deterministic_and_complete():
    rubric = parse_rubric_draft(json.dumps(DRAFT))
    text = render_rubric(rubric)
    assert text == render_rubric(Rubric.model_validate(rubric.model_dump(mode="json")))
    assert "[I1] Diversion of $25.1M" in text
    assert "Relevant if: Moves or hides company funds." in text
    assert "- Eugene Belford (CSO): ebelford@ellingson.com" in text
    assert "Key date range: 1995-10-15 to 1995-10-25" in text
    assert "- Personal travel and social plans" in text
