"""Bounded, read-only diagnostics for one host-graded desktop pair.

Positive token deltas mean native spent more. Child charges are already included.
The host still owns provenance, workflow identity and any policy decision.
"""

from __future__ import annotations

from collections import Counter
from typing import Any

from atr.desktop_trial import OPERATIONS

Row = dict[str, Any]


def _count(value: Any) -> int:
    if type(value) is not int or not 0 <= value < 2**63:
        raise ValueError
    return value


def _verify(row: Row, enabled: bool) -> tuple[str, bool]:
    from atr.first_turn import _children, _first
    from atr.marginal import _grade

    meter = row["meter"]
    turns = meter["turns"]
    _count(row["trial"])
    if (
        not isinstance(row["name"], str)
        or not row["name"]
        or not isinstance(turns, list)
        or not isinstance(row["by_turn"], list)
        or not isinstance(row["required_diagnostics"], list)
        or not isinstance(row["diagnostics"], dict)
        or not isinstance(row["assignment"]["guide_events"], list)
        or meter["issues"] != []
        or _count(row["submit_receipts"])
        or _count(row["delegated_operations"])
        or not _count(meter["cold_start_estimate"])
    ):
        raise ValueError
    cost, passed, cold, profile = _grade(row, enabled)
    _first(row, cost, cold)
    _children(row)
    # A valid grand total is insufficient if a turn, grade, or child bill is absent.
    if sum(_count(g["possible"]) for g in row["by_turn"]) != len(row["checks"]):
        raise ValueError
    for turn, grade in zip(turns, row["by_turn"], strict=True):
        _count(turn["turn"])
        _count(grade["correct"])
        if any(
            not isinstance(turn[k], str) or not turn[k] for k in ("model", "effort", "turn_trigger")
        ):
            raise ValueError
    for field in (
        "receipts",
        "last_usage_checks",
        "commands",
        "command_failures",
        "workbench_calls",
        "workbench_help",
        "workbench_failures",
        "workbench_unknown",
        "atr_mcp",
        "elapsed_ms",
        "noncached",
        "uncached_input",
    ):
        if _count(meter[field]) != sum(_count(t[field]) for t in turns):
            raise ValueError
    for turn in turns:
        if (
            not turn["noncached"]
            or turn["uncached_input"] != turn["noncached"] - turn["usage"]["output_tokens"]
            or turn["command_failures"] > turn["commands"]
            or turn["workbench_unknown"] + turn["workbench_failures"] > turn["workbench_calls"]
            or (not enabled and turn["workbench_help"])
        ):
            raise ValueError
    events = row["local_operations"]
    if not isinstance(events, list) or meter["workbench_calls"] > len(events):
        raise ValueError
    previous = 1
    for event in events:
        previous_turn = _count(event["turn"])
        if (
            not previous <= previous_turn <= len(turns)
            or event["operation"] not in OPERATIONS
            or event["outcome"] not in ("computed", "failed", "direct")
            or event.get("delegated")
        ):
            raise ValueError
        previous = previous_turn
    per_turn = Counter(e["turn"] for e in events)
    if any(t["workbench_calls"] > per_turn[t["turn"]] for t in turns):
        raise ValueError
    return profile, passed


def _cost(native: Row, assisted: Row, hit: int, prefix: str) -> Row:
    delta = native["noncached"] - assisted["noncached"]
    agent = native["agent_noncached"] - assisted["agent_noncached"]
    inputs = native["uncached_input"] - assisted["uncached_input"]
    return {
        prefix + "delta" if prefix else "delivery_delta": delta,
        prefix + "cold_delta" if prefix else "delivery_cold_delta": delta + hit,
        prefix + "input_delta": inputs,
        prefix + "output_delta": delta - inputs,
        prefix + "agent_delta": agent,
        prefix + "parent_delta": delta - agent,
        prefix + "parent_cold_delta": delta + hit - agent,
    }


def diagnose(off: Row, auto: Row) -> Row:
    """Expose individual losses even when a score or the delivery total improves."""
    try:
        left, before = _verify(off, False)
        right, after = _verify(auto, True)
        if left != right or off["trial"] != auto["trial"]:
            raise ValueError
    except (AttributeError, IndexError, KeyError, TypeError, ValueError, OverflowError):
        return dict(trusted=False, flags=["evidence_gap"])

    native, assisted = off["meter"], auto["meter"]
    first, second = native["turns"][0], assisted["turns"][0]
    hit = first["first_request_cached"] - second["first_request_cached"]
    out = dict(
        trusted=True,
        off_passed=before,
        auto_passed=after,
        cache_delta=hit,
        elapsed_delta=native["elapsed_ms"] - assisted["elapsed_ms"],
        command_failures=assisted["command_failures"],
        workbench_failures=assisted["workbench_failures"],
        workbench_help=assisted["workbench_help"],
        extra_failures=max(0, assisted["command_failures"] - native["command_failures"]),
        **_cost(native, assisted, hit, ""),
        **_cost(first, second, hit, "first_"),
    )
    out["followup_delta"] = out["delivery_delta"] - out["first_delta"]
    out["worst_followup_delta"] = min(
        (
            a["noncached"] - b["noncached"]
            for a, b in zip(native["turns"][1:], assisted["turns"][1:], strict=True)
        ),
        default=0,
    )
    for group in ("checks", "diagnostics"):
        a, b = off[group], auto[group]
        out[group + "_lost"] = sum(a[k] and not b[k] for k in a)
        out[group + "_gained"] = sum(b[k] and not a[k] for k in a)

    # Same-name calls are a lead, not proof of repeating an identical calculation.
    calls = [(e["turn"], e["operation"]) for e in auto["local_operations"]]
    out["repeated_operations"] = len(calls) - len(set(calls))
    initial = [op for turn, op in calls if turn == 1]
    out["first_repeated_operations"] = len(initial) - len(set(initial))

    flags = []
    for metric in ("first", "delivery", "followup", "elapsed"):
        if out[metric + "_delta"] < 0:
            flags.append(metric + "_overrun")
    if out["worst_followup_delta"] < 0 and out["followup_delta"] >= 0:
        flags.append("turn_overrun")
    if any(out[k + "_delta"] * out[k + "_cold_delta"] < 0 for k in ("first", "delivery")):
        flags.append("cache_reversal")
    if any(
        out[k + suffix] * out[parent + suffix] < 0
        for k, parent in (("first", "first_parent"), ("delivery", "parent"))
        for suffix in ("_delta", "_cold_delta")
    ):
        flags.append("agent_reversal")
    if out["checks_lost"] or out["diagnostics_lost"]:
        flags.append("quality_regression")
    if before and not after:
        flags.append("completion_regression")
    if not after:
        flags.append("incomplete_delivery")
    if before and after:
        flags.append("quality_ceiling")
    if not any(e["outcome"] == "computed" for e in auto["local_operations"]):
        flags.append("no_operation")
    flags.extend(
        k
        for k in ("repeated_operations", "command_failures", "extra_failures", "workbench_failures")
        if out[k]
    )
    out["flags"] = flags
    return out
