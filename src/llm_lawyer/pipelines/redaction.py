"""Parse and verify the LLM's redaction proposals.

The prompt *asks* for verbatim spans; this module *checks*. A proposal is kept
only if it

1. points at a chunk that was actually in the batch the model was shown, and
2. quotes text that occurs in that chunk — exactly, or after collapsing
   whitespace (PDF extraction reflows line breaks, models re-wrap them).

Anything else is a hallucinated span and is dropped before it can reach the
lawyer's review queue. Labels are normalised onto the industry set
(PRIV, WP, PII, PHI, TS) where the model used a synonym; other defensible
categories the prompt allows are kept, upper-cased.
"""
from __future__ import annotations

import logging
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

from llm_lawyer.llm.structured import extract_json

logger = logging.getLogger(__name__)

INDUSTRY_LABELS = frozenset({"PRIV", "WP", "PII", "PHI", "TS"})

_LABEL_ALIASES = {
    "PRIVILEGE": "PRIV",
    "PRIVILEGED": "PRIV",
    "ACP": "PRIV",
    "ATTORNEY CLIENT": "PRIV",
    "ATTORNEY CLIENT PRIVILEGE": "PRIV",
    "WORK PRODUCT": "WP",
    "ATTORNEY WORK PRODUCT": "WP",
    "TRADE SECRET": "TS",
    "CBI": "TS",
    "CONFIDENTIAL BUSINESS INFORMATION": "TS",
}

MAX_LABEL_LEN = 64


class ChunkLike(Protocol):
    ordinal: int
    page: int | None
    text: str


@dataclass(frozen=True)
class ProposedRedaction:
    chunk_ordinal: int
    span: str
    label: str
    confidence: float | None
    reasoning: str | None


@dataclass
class ParseResult:
    accepted: list[ProposedRedaction] = field(default_factory=list)
    # Proposals dropped because the span is not in the chunk, or the chunk
    # ordinal wasn't in the batch. Surfaced to the UI so the filter is visible.
    rejected: int = 0


def normalise_label(raw: Any) -> str:
    key = " ".join(str(raw or "").upper().replace("-", " ").replace("_", " ").split())
    if not key:
        return "OTHER"
    return _LABEL_ALIASES.get(key, key)[:MAX_LABEL_LEN]


def normalise_confidence(raw: Any) -> float | None:
    """Coerce to [0, 1]. Accepts 0.92, "0.92", 92 or "92%"; anything else → None."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, str):
        try:
            raw = float(raw.strip().rstrip("%"))
        except ValueError:
            return None
    if not isinstance(raw, (int, float)) or math.isnan(raw):
        return None
    value = float(raw)
    if 1.0 < value <= 100.0:  # model answered in percent
        value /= 100.0
    return max(0.0, min(1.0, value))


def span_in_text(span: str, text: str) -> bool:
    """True if ``span`` occurs in ``text`` verbatim or modulo whitespace."""
    if not span:
        return False
    if span in text:
        return True
    return " ".join(span.split()) in " ".join(text.split())


def parse_redaction_response(
    response_text: str, chunk_texts: Mapping[int, str]
) -> ParseResult:
    """Turn one batch's raw LLM output into verified proposals.

    ``chunk_texts`` maps the ordinals shown in this batch to their text.
    """
    data = extract_json(response_text)
    if isinstance(data, dict):
        # Some providers wrap the array: {"redactions": [...]} or a single item.
        data = next((v for v in data.values() if isinstance(v, list)), [data])
    if not isinstance(data, list):
        return ParseResult()

    result = ParseResult()
    seen: set[tuple[int, str, str]] = set()
    for item in data:
        if not isinstance(item, dict):
            continue
        span = str(item.get("span") or "").strip()
        if not span:
            continue
        try:
            ordinal = int(item.get("chunk_ordinal"))
        except (TypeError, ValueError):
            result.rejected += 1
            continue

        chunk_text = chunk_texts.get(ordinal)
        if chunk_text is None or not span_in_text(span, chunk_text):
            logger.warning(
                "span verification failed: %r not in chunk_ordinal=%s", span[:80], ordinal
            )
            result.rejected += 1
            continue

        label = normalise_label(item.get("label"))
        key = (ordinal, " ".join(span.split()), label)
        if key in seen:
            continue
        seen.add(key)

        reasoning = str(item.get("reasoning") or "").strip()
        result.accepted.append(
            ProposedRedaction(
                chunk_ordinal=ordinal,
                span=span,
                label=label,
                confidence=normalise_confidence(item.get("confidence")),
                reasoning=reasoning or None,
            )
        )
    return result


def format_chunk_batch(chunks: Iterable[ChunkLike]) -> str:
    """Render chunks as the ``<excerpts>`` block the batch prompts expect.
    Pages are shown 1-indexed, the way a lawyer reads them."""
    lines = ["<excerpts>"]
    for c in chunks:
        page = f" page={c.page + 1}" if c.page is not None else ""
        lines.append(f"[chunk_ordinal={c.ordinal}{page}]")
        lines.append(c.text)
        lines.append("")
    lines.append("</excerpts>")
    return "\n".join(lines)
