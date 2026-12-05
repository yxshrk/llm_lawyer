"""First-pass relevance review: one decision per document, against the rubric.

The model reads the document (all of it; long documents in consecutive
windows) and answers against the case's :class:`~llm_lawyer.pipelines.rubric.Rubric`:

* ``relevant``: bears on at least one issue. It must name the issue(s) and
  quote the passage(s) that show it. Quotes are checked against the
  document text exactly as redaction spans are, and a "relevant" answer
  with no quote that checks out is downgraded to ``uncertain``.
* ``irrelevant``: nothing in the document bears on any issue.
* ``uncertain``: the lawyer decides. Unknown labels, unverifiable evidence
  and windows that could not be read all end up here. The pipeline never
  turns a failure into "irrelevant", because an irrelevant document drops
  out of review.

For a multi-window document, any relevant window makes the document
relevant. Otherwise any uncertain or failed window makes it uncertain, and
only an all-clear across every window makes it irrelevant.

Nothing here touches the database; ``api/routes/relevancy.py`` persists.
"""
from __future__ import annotations

import asyncio
import logging
import re
import secrets
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from llm_lawyer.llm import client as llm_client
from llm_lawyer.llm.structured import extract_json
from llm_lawyer.pipelines.redaction import normalise_confidence, span_in_text
from llm_lawyer.pipelines.summarise import SummarisableChunk, pack_batches

logger = logging.getLogger(__name__)

Label = Literal["relevant", "uncertain", "irrelevant"]
LABELS: tuple[Label, ...] = ("relevant", "uncertain", "irrelevant")

MAX_EVIDENCE = 3
MAX_QUOTE_CHARS = 500

# Text that looks like it is trying to close or open the prompt's document
# wrapper. The wrapper's tag is random per call, so it can't actually be
# closed; a document that tries anyway is never filed as irrelevant unseen.
_DELIMITER_LIKE = re.compile(r"</?\s*document", re.IGNORECASE)

_LABEL_ALIASES: dict[str, Label] = {
    "relevant": "relevant",
    "responsive": "relevant",
    "irrelevant": "irrelevant",
    "not relevant": "irrelevant",
    "non relevant": "irrelevant",
    "nonrelevant": "irrelevant",
    "not responsive": "irrelevant",
    "non responsive": "irrelevant",
    "nonresponsive": "irrelevant",
    "uncertain": "uncertain",
    "needs review": "uncertain",
    "unsure": "uncertain",
}


@dataclass(frozen=True)
class Evidence:
    quote: str
    issue: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {"quote": self.quote, "issue": self.issue}


@dataclass
class Decision:
    label: Label
    issues: list[str] = field(default_factory=list)
    evidence: list[Evidence] = field(default_factory=list)
    reasoning: str = ""
    confidence: float | None = None
    rejected_quotes: int = 0
    # Set when no part of the document could be reviewed; such a decision is
    # reported but not persisted (no decision was made).
    error: str | None = None


def normalise_label(raw: Any) -> Label:
    key = re.sub(r"[\s_-]+", " ", str(raw or "")).strip().lower()
    return _LABEL_ALIASES.get(key, "uncertain")


def _issue_id(raw: Any, known: Sequence[str]) -> str | None:
    """Accept "I2", "i2" or "I2: Computer intrusion"; reject unknown ids."""
    m = re.match(r"\s*([A-Za-z0-9_-]+)", str(raw or ""))
    if not m:
        return None
    by_fold = {k.casefold(): k for k in known}
    return by_fold.get(m.group(1).casefold())


def _ordered(ids: set[str], order: Sequence[str]) -> list[str]:
    return [i for i in order if i in ids]


def parse_decision(response_text: str, document_text: str, issue_order: Sequence[str]) -> Decision:
    """Validate one model answer against the document it was about.

    ``issue_order`` is the rubric's issue ids in rubric order; issue ids are
    kept only if they appear there, and reported in that order.
    """
    data = extract_json(response_text)
    if not isinstance(data, dict):
        return Decision("uncertain", reasoning="The model's answer could not be read.")

    label = normalise_label(data.get("label"))
    reasoning = str(data.get("reasoning") or "").strip()[:2000]
    confidence = normalise_confidence(data.get("confidence"))

    raw_issues = data.get("issues")
    if isinstance(raw_issues, str):
        raw_issues = [raw_issues]
    issues = {i for i in (_issue_id(x, issue_order) for x in raw_issues or []) if i}

    evidence: list[Evidence] = []
    rejected = 0
    raw_evidence = data.get("evidence") or []
    if isinstance(raw_evidence, (str, dict)):
        raw_evidence = [raw_evidence]
    seen: set[str] = set()
    for item in raw_evidence:
        quote, issue = (item, None) if isinstance(item, str) else (
            (item.get("quote"), item.get("issue")) if isinstance(item, dict) else (None, None)
        )
        quote = str(quote or "").strip()[:MAX_QUOTE_CHARS]
        if not quote:
            continue
        if not span_in_text(quote, document_text):
            rejected += 1
            continue
        key = " ".join(quote.split()).casefold()
        if key in seen:
            continue
        seen.add(key)
        evidence.append(Evidence(quote, _issue_id(issue, issue_order)))
    evidence = evidence[:MAX_EVIDENCE]
    # An issue the model quoted for counts even if it forgot to list it.
    issues |= {e.issue for e in evidence if e.issue}

    if label == "irrelevant" and _DELIMITER_LIKE.search(document_text):
        note = "Contains markup resembling the review prompt's delimiters; needs a lawyer."
        return Decision("uncertain", [], [], f"{reasoning} ({note})" if reasoning else note,
                        None, rejected)
    if label == "irrelevant":
        return Decision("irrelevant", [], [], reasoning, confidence, rejected)

    if label == "relevant" and not (evidence and issues):
        missing = "no quote could be found in the document" if not evidence else (
            "it named no issue from the rubric"
        )
        note = f"Marked relevant, but {missing}; needs a lawyer."
        reasoning = f"{reasoning} ({note})" if reasoning else note
        label = "uncertain"

    return Decision(label, _ordered(issues, issue_order), evidence, reasoning, confidence, rejected)


def combine(decisions: Sequence[Decision], issue_order: Sequence[str]) -> Decision:
    """Fold per-window decisions into one document decision (see module doc)."""
    if not decisions:
        raise ValueError("no decisions to combine")
    if len(decisions) == 1:
        return decisions[0]

    parts = len(decisions)
    rejected = sum(d.rejected_quotes for d in decisions)
    numbered = list(enumerate(decisions, 1))
    reviewed = [(n, d) for n, d in numbered if d.error is None]
    failed = parts - len(reviewed)
    if not reviewed:
        return Decision("uncertain", reasoning="No part of the document could be reviewed.",
                        rejected_quotes=rejected, error=decisions[0].error)

    def merged(label: Label, group: list[tuple[int, Decision]], note: str = "") -> Decision:
        issues = set().union(*(d.issues for _, d in group))
        evidence = [e for _, d in group for e in d.evidence][:MAX_EVIDENCE]
        confidences = [d.confidence for _, d in group if d.confidence is not None]
        # Relevant/uncertain: the strongest window decides. Irrelevant: the least sure.
        pick = min if label == "irrelevant" else max
        reasons = "; ".join(f"Part {n}/{parts}: {d.reasoning}" for n, d in group if d.reasoning)
        return Decision(
            label,
            _ordered(issues, issue_order),
            evidence,
            " ".join(x for x in (reasons, note) if x),
            pick(confidences) if confidences else None,
            rejected,
        )

    relevant = [(n, d) for n, d in reviewed if d.label == "relevant"]
    if relevant:
        return merged("relevant", relevant)
    uncertain = [(n, d) for n, d in reviewed if d.label == "uncertain"]
    unread = f"{failed} of {parts} parts could not be reviewed." if failed else ""
    if uncertain:
        return merged("uncertain", uncertain, unread)
    if failed:
        # Everything that was read is irrelevant, but not everything was read.
        return Decision(
            "uncertain",
            reasoning=f"The parts reviewed bear on no issue, but {unread[0].lower()}{unread[1:]}",
            rejected_quotes=rejected,
        )
    return merged("irrelevant", reviewed)


def join_chunks(texts: Sequence[str]) -> str:
    """Rebuild running text from overlapping chunks.

    Consecutive chunks share an overlap (the chunker repeats the tail of one
    at the head of the next). Where the repeat is exact it is removed so the
    model doesn't read every boundary twice; otherwise chunks are joined as is.
    """
    out = ""
    for text in texts:
        if out:
            tail = out[-4000:]
            probe = text[:32]
            start = tail.find(probe) if probe else -1
            while start != -1 and not text.startswith(tail[start:]):
                start = tail.find(probe, start + 1)
            text = text[len(tail) - start:] if start != -1 else text
            out += "\n" + text.lstrip("\n") if text else ""
        else:
            out = text
    return out


def document_windows(
    chunks: Sequence[SummarisableChunk], max_tokens: int
) -> list[str]:
    """The document as consecutive windows of at most ~``max_tokens`` each."""
    return [join_chunks([c.text for c in group]) for group in pack_batches(chunks, max_tokens)]


def format_document(
    title: str, text: str, *, part: int, parts: int, hints: str = "", tag: str | None = None
) -> str:
    """Wrap the document in a tag the document itself can't predict, so its
    text can't close the wrapper and pose as instructions. ``hints`` are
    search facts built from the rubric (never from document text)."""
    tag = tag or f"document_{secrets.token_hex(6)}"
    where = f' part="{part} of {parts}"' if parts > 1 else ""
    safe_title = title.replace('"', "'").replace("<", "‹").replace(">", "›")
    wrapped = f'<{tag} title="{safe_title}"{where}>\n{text}\n</{tag}>'
    return f"{wrapped}\n\n<search_hints>\n{hints}\n</search_hints>" if hints else wrapped


async def review_document(
    *,
    system_prompt: str,
    title: str,
    windows: Sequence[str],
    issue_order: Sequence[str],
    semaphore: asyncio.Semaphore,
    hints: str = "",
) -> Decision:
    """Review every window (concurrently, bounded by ``semaphore``) and combine."""

    async def one(i: int, text: str) -> Decision:
        user = format_document(title, text, part=i + 1, parts=len(windows), hints=hints)
        try:
            async with semaphore:
                result = await llm_client.chat_completion(
                    [{"role": "system", "content": system_prompt},
                     {"role": "user", "content": user}],
                    task="structured",
                    json_mode=True,
                )
        except Exception as e:
            logger.warning("relevance review failed for %r part %d: %s", title, i + 1, e)
            return Decision("uncertain", error=f"LLM unavailable: {type(e).__name__}")
        return parse_decision(result.text, text, issue_order)

    if not windows:
        # e.g. a scan with no text layer: it may well be relevant.
        return Decision("uncertain", reasoning="No text to review; a lawyer must look at it.")
    decisions = await asyncio.gather(*(one(i, w) for i, w in enumerate(windows)))
    return combine(decisions, issue_order)
