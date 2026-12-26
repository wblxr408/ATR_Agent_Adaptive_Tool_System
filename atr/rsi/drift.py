"""Advisory drift signals. Only the host can authorize a version switch."""

from __future__ import annotations

import math
from statistics import median
from typing import TYPE_CHECKING

from atr.rsi.contracts import DriftAlert

if TYPE_CHECKING:
    from atr.evolution import Evolution


def wilson_lower_bound(failures: int, total: int, z: float = 1.96) -> float:
    if not 0 <= failures <= total or not math.isfinite(z) or z <= 0:
        raise ValueError("invalid failure counts or confidence parameter")
    if not failures:
        return 0.0
    p = failures / total
    margin = z * math.sqrt((p * (1 - p) + z * z / (4 * total)) / total)
    return max(0.0, (p + z * z / (2 * total) - margin) / (1 + z * z / total))


class LatencyEWMA:
    def __init__(self, reference_ms: float, alpha: float = 0.2, ratio_threshold: float = 1.25,
                 consecutive_required: int = 3) -> None:
        if (not math.isfinite(reference_ms) or reference_ms <= 0 or not 0 < alpha <= 1
                or not math.isfinite(ratio_threshold) or ratio_threshold <= 1
                or consecutive_required < 1):
            raise ValueError("invalid latency baseline or detection parameters")
        self.reference_ms = reference_ms
        self.alpha = alpha
        self.threshold = math.log(ratio_threshold)
        self.required = consecutive_required
        self.log_ratio = 0.0
        self.consecutive = 0

    def update(self, latency_ms: float) -> bool:
        if not math.isfinite(latency_ms) or latency_ms < 0:
            raise ValueError("invalid latency")
        # Sub-millisecond runs may have been rounded to zero by the host clock.
        observed = math.log((latency_ms or min(0.5, self.reference_ms)) / self.reference_ms)
        self.log_ratio += self.alpha * (observed - self.log_ratio)
        # A single extreme spike must not keep the counter running after recovery.
        if self.log_ratio > self.threshold and observed > self.threshold:
            self.consecutive += 1
        else:
            self.consecutive = 0
        return self.consecutive >= self.required


def detect_drift(
    outcomes: list[bool], latencies_ms: list[float] | None = None, *, min_samples: int = 24,
    error_threshold: float = 0.10, reference_ms: float | None = None, latency_ratio: float = 1.25,
) -> DriftAlert:
    """True denotes success. Without an external baseline, freeze the first half-window."""
    if min_samples < 1 or not 0 <= error_threshold <= 1:
        raise ValueError("invalid sample count or error threshold")
    n = len(outcomes)
    failures = outcomes.count(False)
    lower = wilson_lower_bound(failures, n)
    errors = n >= min_samples and lower > error_threshold
    latency = False
    ratio = None
    if latencies_ms is not None:
        if len(latencies_ms) != n:
            raise ValueError("latencies and outcomes must be paired")
        if n > 0:
            start = 0
            if reference_ms is None:
                start = min(n, max(1, min_samples // 2))
                reference_ms = max(0.5, median(latencies_ms[:start]))
            detector = LatencyEWMA(reference_ms, ratio_threshold=latency_ratio)
            for ms in latencies_ms[start:]:
                latency = detector.update(ms)
            ratio = math.exp(detector.log_ratio)
    return DriftAlert(
        triggered=errors or (latency and n >= min_samples), samples=n, failures=failures,
        error_lower_bound=lower, error_drift=errors, latency_drift=latency and n >= min_samples,
        latency_ratio=ratio,
    )


def check_rollback_safety(
    evolution: Evolution, target_version: str, incident_cases: list[str], prior_repair_cases: list[str],
) -> tuple[bool, list[str]]:
    if not incident_cases:
        return False, ["missing_incident"]
    _, failures = evolution._rollback_trials(target_version, [*incident_cases, *prior_repair_cases])
    return not failures, failures
