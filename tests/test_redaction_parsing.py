"""Span verification: the model is asked for verbatim spans; we check."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from llm_lawyer.pipelines.redaction import (
    format_chunk_batch,
    normalise_confidence,
    normalise_label,
    parse_redaction_response,
    span_in_text,
)

CHUNKS = {
    7: "From: Jane Doe\nSubject: RE: Widget Corp strategy (PRIVILEGED)\nSSN on file: 987-65-4321.",
    8: "Lunch is at noon in the\nlarge conference room.",
}


def _parse(items):
    return parse_redaction_response(json.dumps(items), CHUNKS)


def test_verbatim_span_is_accepted():
    res = _parse([{"chunk_ordinal": 7, "span": "SSN on file: 987-65-4321", "label": "PII",
                   "confidence": 0.99, "reasoning": "SSN."}])
    assert res.rejected == 0
    [r] = res.accepted
    assert (r.chunk_ordinal, r.span, r.label, r.confidence) == (7, "SSN on file: 987-65-4321", "PII", 0.99)


def test_hallucinated_span_is_rejected():
    res = _parse([{"chunk_ordinal": 7, "span": "SSN on file: 123-45-6789", "label": "PII"}])
    assert res.accepted == []
    assert res.rejected == 1


def test_span_attributed_to_the_wrong_chunk_is_rejected():
    # The text exists — but in chunk 7, not chunk 8.
    res = _parse([{"chunk_ordinal": 8, "span": "987-65-4321", "label": "PII"}])
    assert res.accepted == [] and res.rejected == 1


def test_chunk_outside_the_batch_is_rejected():
    res = _parse([{"chunk_ordinal": 99, "span": "anything", "label": "PII"}])
    assert res.accepted == [] and res.rejected == 1


def test_whitespace_reflow_still_verifies():
    # PDF extraction broke the line; the model re-joined it.
    res = _parse([{"chunk_ordinal": 8, "span": "in the large conference room", "label": "TS"}])
    assert len(res.accepted) == 1


def test_malformed_items_are_skipped_not_fatal():
    res = _parse(["not a dict", {"span": ""}, {"chunk_ordinal": "x", "span": "Jane"},
                  {"chunk_ordinal": 7, "span": "Jane Doe", "label": "PII"}])
    assert [r.span for r in res.accepted] == ["Jane Doe"]


def test_duplicates_collapse():
    item = {"chunk_ordinal": 7, "span": "Jane Doe", "label": "PII"}
    assert len(_parse([item, dict(item)]).accepted) == 1


def test_wrapped_object_and_code_fences_are_tolerated():
    payload = {"redactions": [{"chunk_ordinal": 7, "span": "Jane Doe", "label": "PII"}]}
    text = "```json\n" + json.dumps(payload) + "\n```"
    assert len(parse_redaction_response(text, CHUNKS).accepted) == 1


def test_garbage_response_yields_nothing():
    res = parse_redaction_response("I could not find anything to redact.", CHUNKS)
    assert res.accepted == [] and res.rejected == 0


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("pii", "PII"),
        ("Privileged", "PRIV"),
        ("attorney-client privilege", "PRIV"),
        ("work_product", "WP"),
        ("Trade Secret", "TS"),
        ("export-controlled", "EXPORT CONTROLLED"),  # other defensible categories survive
        ("", "OTHER"),
        (None, "OTHER"),
    ],
)
def test_labels_normalise_onto_industry_set(raw, expected):
    assert normalise_label(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(0.92, 0.92), ("0.5", 0.5), (92, 0.92), ("80%", 0.8), (250, 1.0), (-1, 0.0),
     (True, None), ("high", None), (None, None), (float("nan"), None)],
)
def test_confidence_is_clamped_to_unit_interval(raw, expected):
    result = normalise_confidence(raw)
    if expected is None:
        assert result is None
    else:
        assert result == pytest.approx(expected)


def test_span_in_text_rejects_empty():
    assert not span_in_text("", "anything")


def test_batch_format_shows_one_indexed_pages():
    chunks = [SimpleNamespace(ordinal=3, page=0, text="alpha"),
              SimpleNamespace(ordinal=4, page=None, text="beta")]
    rendered = format_chunk_batch(chunks)
    assert "[chunk_ordinal=3 page=1]\nalpha" in rendered
    assert "[chunk_ordinal=4]\nbeta" in rendered
