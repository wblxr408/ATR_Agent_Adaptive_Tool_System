"""Shared count metrics. Counter categories are not price multipliers."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

BASE = ("input_tokens", "cached_input_tokens", "output_tokens")
COUNTERS = (*BASE, "reasoning_output_tokens", "cache_write_input_tokens")


def noncached(usage: Mapping[str, Any]) -> int:
    """Include newly written input and reasoning exactly once. Never estimate a missing bill."""
    if not isinstance(usage, Mapping) or not all(k in usage for k in BASE):
        raise ValueError("incomplete token usage")
    if any(type(usage.get(k, 0)) is not int or usage.get(k, 0) < 0 for k in COUNTERS):
        raise ValueError("invalid token counter")
    full, cached, output = (usage[k] for k in BASE)
    if (
        cached + usage.get("cache_write_input_tokens", 0) > full
        or usage.get("reasoning_output_tokens", 0) > output
        or (
            "total_tokens" in usage
            and (type(usage["total_tokens"]) is not int or usage["total_tokens"] != full + output)
        )
    ):
        raise ValueError("inconsistent token counters")
    return int(full - cached + output)


def effective_cost(tokens: int | None, passed: int) -> float | None:
    """Failed attempts remain in tokens. No usable delivery means no finite unit cost."""
    return tokens / passed if tokens is not None and passed > 0 else None


def savings(before: float | None, after: float | None) -> float | None:
    return 1 - after / before if before and after is not None else None


def diagnostics_valid(row: Mapping[str, Any]) -> bool:
    """Check completeness independently from the pass/fail value of each check."""
    observed = row.get("diagnostics", {})
    if not isinstance(observed, dict):
        return False
    required = row.get("required_diagnostics", list(observed))
    return (
        isinstance(required, (list, tuple))
        and all(isinstance(key, str) for key in required)
        and set(required) == observed.keys()
        and len(required) == len(observed)
        and all(type(v) is bool for v in observed.values())
    )


def diagnostics_pass(row: Mapping[str, Any]) -> bool:
    return diagnostics_valid(row) and all(row.get("diagnostics", {}).values())
