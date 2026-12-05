"""Search signals: matching rules and queue priority (no database)."""
from __future__ import annotations

from datetime import UTC, datetime

import pytest

from llm_lawyer.pipelines.rubric import Issue, Person, Rubric
from llm_lawyer.rag.signals import (
    Signals,
    in_date_range,
    issue_query,
    match_people,
    rubric_terms,
)

BELFORD = Person(name="Eugene Belford", identifiers=["ebelford", "The Plague"])
WALLACE = Person(name="Margo Wallace", identifiers=["mwallace@ellingson.com"])


@pytest.mark.parametrize(
    ("sender", "recipients", "expected"),
    [
        ("Eugene Belford <eb@ellingson.com>", None, ["Eugene Belford (sender)"]),
        ("ebelford@ellingson.com", "MWALLACE@ellingson.com", ["Eugene Belford (sender)",
                                                              "Margo Wallace (recipient)"]),
        ("the plague <x@y.com>", None, ["Eugene Belford (sender)"]),
        # Whole tokens only: "ebelford" is not "belford", "xebelford" is not "ebelford".
        ("xebelford@ellingson.com", "notmwallace@ellingson.com", []),
        (None, None, []),
    ],
)
def test_people_match_on_whole_names_and_identifiers(sender, recipients, expected):
    assert match_people([BELFORD, WALLACE], sender, recipients) == expected


def test_sender_wins_over_recipient_for_the_same_person():
    assert match_people([BELFORD], "ebelford@x.com", "ebelford@x.com") == ["Eugene Belford (sender)"]


def test_date_range_is_inclusive_and_optional():
    rubric = Rubric(issues=[Issue(id="I1", title="A")], date_from="1995-10-15", date_to="1995-10-25")
    at = lambda d: datetime.fromisoformat(f"{d}T23:59:00+00:00")  # noqa: E731
    assert in_date_range(rubric, at("1995-10-15")) is True
    assert in_date_range(rubric, at("1995-10-25")) is True
    assert in_date_range(rubric, at("1995-10-26")) is False
    assert in_date_range(rubric, None) is None
    open_ended = Rubric(issues=[Issue(id="I1", title="A")], date_from="1995-10-15")
    assert in_date_range(open_ended, at("2001-01-01")) is True
    assert in_date_range(Rubric(issues=[Issue(id="I1", title="A")]), at("1995-10-20")) is None


def test_rubric_terms_merge_case_and_issue_terms_once():
    rubric = Rubric(
        issues=[Issue(id="I1", title="A", key_terms=["Da Vinci", "Gibson"]),
                Issue(id="I2", title="B", key_terms=["gibson", "worm"])],
        key_terms=["Gibson", "Plague"],
    )
    assert rubric_terms(rubric) == ["Gibson", "Plague", "Da Vinci", "worm"]


def test_issue_query_combines_title_description_and_terms():
    issue = Issue(id="I1", title="Diversion", description="Hides funds.", key_terms=["Da Vinci"])
    assert issue_query(issue) == "Diversion. Hides funds.. Da Vinci"
    assert issue_query(Issue(id="I2", title="Bare")) == "Bare"


def test_priority_prefers_documents_with_more_evidence_of_relevance():
    hot = Signals(issue_similarity={"I1": 0.42, "I2": 0.1}, terms=["Da Vinci", "Gibson"],
                  people=["Eugene Belford (sender)"], in_date_range=True)
    similar_only = Signals(issue_similarity={"I1": 0.42})
    cold = Signals(issue_similarity={"I1": 0.05}, in_date_range=False)
    assert hot.priority > similar_only.priority > cold.priority
    assert Signals().priority == 0.0


def test_hints_are_factual_and_omit_similarity():
    sig = Signals(issue_similarity={"I1": 0.9}, terms=["Da Vinci"],
                  people=["Eugene Belford (sender)"],
                  sent_at=datetime(1995, 10, 20, 9, 30, tzinfo=UTC), in_date_range=True)
    assert sig.hints() == (
        "Case terms found by search: Da Vinci\n"
        "Key people in the header: Eugene Belford (sender)\n"
        "Sent 1995-10-20, inside the key date range"
    )
    assert "0.9" not in sig.hints()
    assert Signals().hints() == ""
    assert sig.as_dict()["priority"] == pytest.approx(0.9 + 0.05 + 0.1 + 0.1)
