"""Sentence-aware recursive chunker."""
from __future__ import annotations

import pytest

from llm_lawyer.rag.chunker import ParsedBlock, _count_tokens, chunk_blocks


def _para(n: int, tag: str) -> str:
    return " ".join(f"{tag}{i}." for i in range(n))


def _doc(*paras: str, page: int = 0) -> list[ParsedBlock]:
    return [ParsedBlock(page=page, text="\n\n".join(paras), bbox=[0, 0, 10, 10])]


@pytest.mark.parametrize(("target", "overlap"), [(200, 60), (120, 30), (500, 80), (64, 0)])
def test_no_chunk_exceeds_target(target, overlap):
    blocks = _doc(_para(60, "a"), _para(60, "b"), _para(150, "c"), _para(60, "d"), "x" * 3000)
    chunks = chunk_blocks(blocks, target_tokens=target, overlap_tokens=overlap)
    assert chunks
    for c in chunks:
        assert c.token_count <= target
        assert _count_tokens(c.text) <= target + 2  # joins may merge a token or two


def test_overlap_is_trailing_sentences_not_a_whole_paragraph():
    """Regression: a paragraph-sized trailing piece used to be carried whole
    as "overlap", producing a chunk nearly double the target."""
    chunks = chunk_blocks(_doc(_para(60, "a"), _para(60, "b")), target_tokens=200, overlap_tokens=60)
    assert len(chunks) == 2
    first, second = chunks
    carried = second.text.split("\n")[0]
    assert carried.startswith("a")  # tail of the previous chunk...
    assert first.text.endswith(carried)  # ...repeated verbatim
    assert _count_tokens(carried) <= 60
    assert "a0." not in second.text  # ...not the whole paragraph


def test_every_piece_of_text_survives():
    paras = [_para(40, t) for t in "abcdef"]
    chunks = chunk_blocks(_doc(*paras), target_tokens=100, overlap_tokens=20)
    joined = " ".join(c.text for c in chunks)
    for t in "abcdef":
        for i in range(40):
            assert f"{t}{i}." in joined


def test_ordinals_are_contiguous_and_pages_preserved():
    blocks = [
        ParsedBlock(page=0, text=_para(80, "p"), bbox=[1, 2, 3, 4]),
        ParsedBlock(page=3, text=_para(80, "q"), bbox=[5, 6, 7, 8]),
    ]
    chunks = chunk_blocks(blocks, target_tokens=100, overlap_tokens=0)
    assert [c.ordinal for c in chunks] == list(range(len(chunks)))
    assert chunks[0].page == 0 and chunks[0].bbox == [1, 2, 3, 4]
    assert chunks[-1].page == 3


def test_unbreakable_text_is_hard_sliced():
    chunks = chunk_blocks([ParsedBlock(page=0, text="z" * 5000, bbox=None)],
                          target_tokens=100, overlap_tokens=0)
    assert len(chunks) > 1 and all(c.token_count <= 100 for c in chunks)


def test_defaults_come_from_settings(settings, monkeypatch):
    monkeypatch.setattr(settings, "chunk_size_tokens", 50)
    monkeypatch.setattr(settings, "chunk_overlap_tokens", 0)
    chunks = chunk_blocks(_doc(_para(100, "s")))
    assert len(chunks) > 1 and all(c.token_count <= 50 for c in chunks)


def test_blank_blocks_produce_no_chunks():
    assert chunk_blocks([ParsedBlock(page=0, text="   \n ", bbox=None)]) == []
