"""Bench scorer semantics and defensive JSON extraction."""
from __future__ import annotations

import pytest

from llm_lawyer.bench.scorers import score_relevancy
from llm_lawyer.llm.structured import extract_json


def _accuracy(checks):
    return next(c for c in checks if c.name == "accuracy")


def test_critical_entry_counts_the_same_verdict_in_aggregate():
    """Regression: a critical-false-positive entry predicted "irrelevant"
    passed its own check but was tallied as a miss in aggregate accuracy."""
    gt = [
        {"file": "vacation.mbox", "expected": "uncertain", "critical_false_positive": True},
        {"file": "pii.mbox", "expected": "relevant"},
    ]
    checks = score_relevancy(gt, {"vacation.mbox": "irrelevant", "pii.mbox": "relevant"})
    vacation = next(c for c in checks if c.name == "vacation.mbox")
    assert vacation.passed and vacation.severity == "critical"
    assert _accuracy(checks).detail.startswith("2/2")


def test_relevant_predicted_uncertain_is_not_a_miss_but_irrelevant_is():
    gt = [{"file": "a", "expected": "relevant"}, {"file": "b", "expected": "relevant"}]
    checks = score_relevancy(gt, {"a": "uncertain", "b": "irrelevant"})
    by_name = {c.name: c.passed for c in checks}
    assert by_name["a"] and not by_name["b"]


def test_critical_false_positive_fails_when_predicted_relevant():
    gt = [{"file": "v", "expected": "irrelevant", "critical_false_positive": True}]
    check = score_relevancy(gt, {"v": "relevant"})[0]
    assert not check.passed and check.severity == "critical"


def test_recall_and_needs_review_share_expose_the_tradeoff():
    gt = [{"file": f"r{i}", "expected": "relevant"} for i in range(4)]
    gt += [{"file": f"x{i}", "expected": "irrelevant"} for i in range(6)]
    everything_deferred = {e["file"]: "uncertain" for e in gt}
    checks = {c.name: c for c in score_relevancy(gt, everything_deferred)}
    assert checks["recall (relevant kept for review)"].passed  # 4/4 kept…
    assert not checks["needs-review share"].passed  # …by sending 100% to a lawyer
    one_miss = {**{e["file"]: e["expected"] for e in gt}, "r0": "irrelevant"}
    checks = {c.name: c for c in score_relevancy(gt, one_miss)}
    assert checks["recall (relevant kept for review)"].detail == "3/4 = 75%"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('{"a": 1}', {"a": 1}),
        ('```json\n[1, 2]\n```', [1, 2]),
        ('Sure! Here you go: {"label": "relevant"} hope that helps', {"label": "relevant"}),
        ("no json here", None),
        ("", None),
    ],
)
def test_extract_json(text, expected):
    assert extract_json(text) == expected
