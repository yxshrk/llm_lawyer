"""How good is the relevance review? Estimates from lawyer-checked samples.

The AI's two piles are checked by drawing a simple random sample from each
and having a lawyer decide every sampled document:

* **precision**: the share of the "relevant" pile the lawyer confirms;
* **elusion**: the share of the "not relevant" pile the lawyer finds
  relevant, i.e. what the review would have let slip out of production.

From those, and from the lawyer's decisions on the "needs review" pile:

    found  = precision x |AI relevant| + |needs-review the lawyer found relevant|
    missed = elusion   x |AI not relevant|
    recall = found / (found + missed)

The recall range combines the ends of the two Wilson intervals (low precision
with high elusion, and the reverse). That is conservative rather than an
exact interval, but it is the number to put in front of a court: "with this
sample we can say recall is at least X".
"""
from __future__ import annotations

import math
from dataclasses import dataclass


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float] | None:
    """95% Wilson score interval for k successes in n trials."""
    if n <= 0:
        return None
    p = k / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return max(0.0, centre - half), min(1.0, centre + half)


@dataclass(frozen=True)
class Proportion:
    k: int
    n: int

    @property
    def value(self) -> float | None:
        return self.k / self.n if self.n else None

    @property
    def interval(self) -> tuple[float, float] | None:
        return wilson(self.k, self.n)

    def as_dict(self) -> dict:
        lo_hi = self.interval
        return {
            "k": self.k,
            "n": self.n,
            "value": self.value,
            "low": lo_hi[0] if lo_hi else None,
            "high": lo_hi[1] if lo_hi else None,
        }


@dataclass(frozen=True)
class RecallEstimate:
    value: float
    low: float
    high: float
    estimated_found: float
    estimated_missed: float

    def as_dict(self) -> dict:
        return {
            "value": self.value,
            "low": self.low,
            "high": self.high,
            "estimated_found": self.estimated_found,
            "estimated_missed": self.estimated_missed,
        }


def _ratio(found: float, missed: float) -> float:
    return found / (found + missed) if found + missed > 0 else 1.0


def estimate_recall(
    *,
    precision: Proportion,
    elusion: Proportion,
    ai_relevant: int,
    ai_irrelevant: int,
    confirmed_from_review: int = 0,
) -> RecallEstimate | None:
    """None until both samples have at least one lawyer decision."""
    p, e = precision.interval, elusion.interval
    if p is None or e is None or precision.value is None or elusion.value is None:
        return None
    found = precision.value * ai_relevant + confirmed_from_review
    missed = elusion.value * ai_irrelevant
    return RecallEstimate(
        value=_ratio(found, missed),
        low=_ratio(p[0] * ai_relevant + confirmed_from_review, e[1] * ai_irrelevant),
        high=_ratio(p[1] * ai_relevant + confirmed_from_review, e[0] * ai_irrelevant),
        estimated_found=found,
        estimated_missed=missed,
    )
