"""Prompt rendering and cache-friendly message ordering."""
from __future__ import annotations

from llm_lawyer.llm import prompts as PROMPTS


def test_chat_prefix_is_stable_across_turns():
    """Turn N's request must be an exact prefix of turn N+1's (minus the new
    user message), or provider prompt caching misses on everything after the
    system prompt."""
    system = PROMPTS.render(PROMPTS.CHAT_SYSTEM, {"case_summary": "Acme v. Widget"})
    turn1 = PROMPTS.build_chat_messages(system, [], "<document_excerpts>A</document_excerpts>", "Q1")
    history = [
        {"role": "user", "content": "Q1"},
        {"role": "assistant", "content": "A1 [#1]"},
    ]
    turn2 = PROMPTS.build_chat_messages(system, history, "<document_excerpts>B</document_excerpts>", "Q2")

    assert turn2[0] == turn1[0]
    assert turn2[1:3] == history
    assert turn2[-1]["role"] == "user"
    assert "<document_excerpts>B" in turn2[-1]["content"]
    assert turn2[-1]["content"].endswith("Question: Q2")
    # Retrieved excerpts appear only in the final message, never in the prefix.
    for m in turn2[:-1]:
        assert "<document_excerpts>A" not in m["content"]
        assert "<document_excerpts>B" not in m["content"]


def test_render_fills_missing_placeholders_with_empty_string():
    out = PROMPTS.render("A {case_summary} B {not_supplied} C", {"case_summary": "x"})
    assert out == "A x B  C"


def test_redaction_prompt_renders_despite_json_braces_in_rules():
    rendered = PROMPTS.render(PROMPTS.REDACTION_SYSTEM, {"case_summary": "Acme"})
    assert "Acme" in rendered
    assert '"chunk_ordinal": 7' in rendered  # worked example survives escaping


def test_context_block_numbers_excerpts_with_one_indexed_pages():
    block = PROMPTS.build_context_block(
        [{"n": 1, "page": 0, "text": "alpha"}, {"n": 2, "page": None, "text": "beta"}]
    )
    assert "[#1] page=1\nalpha" in block
    assert "[#2]\nbeta" in block
