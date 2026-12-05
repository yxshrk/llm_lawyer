"""Review-quality estimates from lawyer-checked samples."""
from __future__ import annotations

import pytest

from llm_lawyer.pipelines.metrics import Proportion, estimate_recall, wilson


def test_wilson_interval_matches_reference_values():
    lo, hi = wilson(18, 20)  # 90% observed
    assert lo == pytest.approx(0.699, abs=1e-3) and hi == pytest.approx(0.972, abs=1e-3)
    lo, hi = wilson(0, 30)  # no misses seen is not "no misses"
    assert lo == 0.0 and hi == pytest.approx(0.114, abs=1e-3)
    assert wilson(0, 0) is None


def test_proportion_reports_value_and_interval():
    p = Proportion(3, 4).as_dict()
    assert p["value"] == 0.75 and p["low"] < 0.75 < p["high"]
    assert Proportion(0, 0).as_dict() == {"k": 0, "n": 0, "value": None, "low": None, "high": None}


def test_recall_combines_precision_elusion_and_resolved_reviews():
    # 100 AI-relevant at 90% precision = 90 found, plus 5 confirmed from the
    # needs-review pile; 1,000 AI-not-relevant at 1% elusion = 10 missed.
    r = estimate_recall(precision=Proportion(18, 20), elusion=Proportion(1, 100),
                        ai_relevant=100, ai_irrelevant=1000, known_relevant=5)
    assert r.estimated_found == pytest.approx(95)
    assert r.estimated_missed == pytest.approx(10)
    assert r.value == pytest.approx(95 / 105)
    assert r.low < r.value < r.high


def test_recall_needs_a_checked_document_in_both_samples():
    assert estimate_recall(precision=Proportion(5, 5), elusion=Proportion(0, 0),
                           ai_relevant=10, ai_irrelevant=10) is None


def test_zero_elusion_still_has_an_honest_lower_bound():
    r = estimate_recall(precision=Proportion(20, 20), elusion=Proportion(0, 50),
                        ai_relevant=40, ai_irrelevant=2000)
    assert r.value == 1.0
    assert r.low < 0.5  # 50 clean samples can't rule out ~7% of 2,000 being relevant


def test_no_relevant_documents_anywhere_is_not_full_recall():
    # Nothing the AI called relevant held up and nothing was missed: 0/0.
    assert estimate_recall(precision=Proportion(0, 10), elusion=Proportion(0, 10),
                           ai_relevant=10, ai_irrelevant=10) is None
