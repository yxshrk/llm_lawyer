"""Recursive, sentence-aware chunker.

Splits text along a hierarchy of separators (paragraph → line → sentence →
clause → word) rather than a dumb token packer. Semantic boundaries matter
for legal docs: contract sections, signature blocks, enumerations get
preserved instead of cut mid-thought.

Still token-aware — each chunk targets ~500 tokens with ~80 tokens of
overlap. Overlap is carried between chunks as a **list of trailing
pieces** (not characters or bytes), so the prefix of chunk N+1 is always
a coherent sentence boundary, never mid-word.

bbox union per chunk uses the first page's rectangle — if a chunk
straddles pages, highlighting lands on the first page, which is the
typical attorney-review UX expectation.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache

import tiktoken

from llm_lawyer.config import get_settings


@dataclass
class ParsedBlock:
    page: int
    text: str
    bbox: list[float] | None


@dataclass
class Chunk:
    ordinal: int
    page: int
    text: str
    bbox: list[float] | None
    token_count: int


@lru_cache
def _encoder():
    return tiktoken.get_encoding("cl100k_base")


def _count_tokens(text: str) -> int:
    return len(_encoder().encode(text))


# Sentence boundary as a lookbehind, so the terminator stays with its sentence.
_SENTENCE_BOUNDARY = r"(?<=[.!?])\s+"

# Recursive separators: coarse → fine. Each block is split at the first
# separator that produces pieces ≤ target.
_SEPARATORS = [
    "\n\n",     # paragraphs
    "\n",       # line breaks
    _SENTENCE_BOUNDARY,
    "; ",       # clauses
    ", ",       # softer clauses
    " ",        # words
]


def _split(text: str, separator: str) -> list[str]:
    if separator.startswith("(?<="):
        return re.split(separator, text)
    return text.split(separator)


def _recursive_split(text: str, target_tokens: int) -> list[str]:
    """Return a list of strings each under target_tokens, splitting at the
    coarsest separator possible."""
    if _count_tokens(text) <= target_tokens:
        return [text]
    for sep in _SEPARATORS:
        pieces = _split(text, sep)
        if len(pieces) == 1:
            continue
        # Recurse into any piece that's still too big.
        out: list[str] = []
        for p in pieces:
            p = p.strip()
            if not p:
                continue
            if _count_tokens(p) > target_tokens:
                out.extend(_recursive_split(p, target_tokens))
            else:
                out.append(p)
        return out
    # Ultimate fallback: hard token-slice.
    ids = _encoder().encode(text)
    return [
        _encoder().decode(ids[i : i + target_tokens])
        for i in range(0, len(ids), target_tokens)
    ]


def _union_bbox(
    a: list[float] | None, b: list[float] | None
) -> list[float] | None:
    if a is None:
        return b
    if b is None:
        return a
    return [min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3])]


@dataclass
class _Piece:
    text: str
    page: int
    bbox: list[float] | None
    tokens: int


def chunk_blocks(
    blocks: list[ParsedBlock],
    target_tokens: int | None = None,
    overlap_tokens: int | None = None,
) -> list[Chunk]:
    """Pack parsed blocks into chunks using sentence-aware recursive splitting.

    Each block is first split into pieces no larger than ``target_tokens``
    (coarsest separator first), then pieces are greedily packed into chunks
    of at most ``target_tokens``. Up to ``overlap_tokens`` of trailing
    sentences are repeated at the start of the next chunk.

    ``target_tokens``/``overlap_tokens`` default to ``chunk_size_tokens`` and
    ``chunk_overlap_tokens`` from settings (500/80). They used to be hardcoded
    here while the settings sat unread, which meant changing the config changed
    nothing — the classic way to think you've tuned a parameter when you
    haven't. Settings are now the single place these values live.
    """
    s = get_settings()
    if target_tokens is None:
        target_tokens = s.chunk_size_tokens
    if overlap_tokens is None:
        overlap_tokens = s.chunk_overlap_tokens
    pieces: list[_Piece] = []
    for b in blocks:
        text = b.text.strip()
        if not text:
            continue
        for frag in _recursive_split(text, target_tokens):
            frag = frag.strip()
            if not frag:
                continue
            pieces.append(
                _Piece(text=frag, page=b.page, bbox=b.bbox, tokens=_count_tokens(frag))
            )

    chunks: list[Chunk] = []
    cur: list[_Piece] = []
    cur_tokens = 0
    fresh = 0  # pieces in ``cur`` that weren't carried over as overlap

    def _emit() -> None:
        first_page = cur[0].page
        bbox: list[float] | None = None
        for p in cur:
            if p.page == first_page and p.bbox is not None:
                bbox = _union_bbox(bbox, p.bbox)
        chunks.append(
            Chunk(
                ordinal=len(chunks),
                page=first_page,
                text="\n".join(p.text for p in cur),
                bbox=bbox,
                token_count=cur_tokens,
            )
        )

    for piece in pieces:
        if fresh and cur_tokens + piece.tokens > target_tokens:
            _emit()
            cur = _overlap_tail(cur, overlap_tokens)
            cur_tokens = sum(p.tokens for p in cur)
            fresh = 0
        # Overlap is best-effort: re-trim it to whatever room the next piece
        # leaves rather than let a chunk exceed the target.
        if cur and cur_tokens + piece.tokens > target_tokens:
            cur = _overlap_tail(cur, target_tokens - piece.tokens)
            cur_tokens = sum(p.tokens for p in cur)
        cur.append(piece)
        cur_tokens += piece.tokens
        fresh += 1

    if fresh:
        _emit()
    return chunks


def _overlap_tail(pieces: list[_Piece], overlap_tokens: int) -> list[_Piece]:
    """Trailing text of ``pieces`` worth at most ``overlap_tokens``, cut on
    sentence boundaries so the next chunk starts cleanly. A trailing piece
    larger than the budget contributes its last sentences, never the whole
    piece — otherwise a paragraph-sized "overlap" duplicates most of the
    previous chunk."""
    if overlap_tokens <= 0:
        return []
    tail: list[_Piece] = []
    budget = overlap_tokens
    for p in reversed(pieces):
        if p.tokens <= budget:
            tail.insert(0, p)
            budget -= p.tokens
            continue
        kept: list[str] = []
        for sentence in reversed(_split(p.text, _SENTENCE_BOUNDARY)):
            sentence = sentence.strip()
            t = _count_tokens(sentence)
            if not sentence or t > budget:
                break
            kept.insert(0, sentence)
            budget -= t
        if kept:
            text = " ".join(kept)
            tail.insert(0, _Piece(text=text, page=p.page, bbox=p.bbox, tokens=_count_tokens(text)))
        break
    return tail
