"""Host policy for workflow edit limits and release evidence."""

from __future__ import annotations

import statistics
from typing import Literal

from pydantic import Field

from atr.models import Contract, Json

ChangeKind = Literal["workflow", "runtime", "oracle"]


class AdaptiveEdits(Contract):
    conservative_cold_start: bool = False
    minimum: int = Field(default=1, ge=1)
    decay: float = Field(default=0.5, ge=0, lt=1)
    variance_limit: float = Field(default=0.5, gt=0)

    def budget(self, ceiling: int, batches: list[list[int | None]], uncovered: int) -> Json:
        floor = min(self.minimum, ceiling)
        ema = 0.0
        count: int | None = None
        unscored_present = False
        mean_delta = 0.0
        for batch in batches:
            valid = [delta for delta in batch if delta is not None]
            count = len(valid)
            unscored_present |= count < len(batch)
            mean_delta = statistics.fmean(valid) if valid else 0.0
            if count >= 2:
                ema = self.decay * ema + (1 - self.decay) * statistics.variance(valid)
        limit = max(floor, round(ceiling * (1 - min(1.0, ema / self.variance_limit))))
        if (uncovered or unscored_present or (count is None and self.conservative_cold_start)
                or (count is not None and (count < 2 or mean_delta <= 0))):
            limit = floor
        return {"limit": limit, "minimum": floor, "maximum": ceiling,
                "valid_pairs": count, "variance_ema": ema, "uncovered_consumers": uncovered}


def review_requirements(kind: ChangeKind, *, shared: bool = False) -> list[str]:
    if kind == "oracle":
        return ["oracle-self-check", "host-review"]
    if kind == "runtime":
        return ["version-regression", "downstream-shadow", "host-review"]
    return ["replay", "downstream-shadow"] if shared else ["replay"]
