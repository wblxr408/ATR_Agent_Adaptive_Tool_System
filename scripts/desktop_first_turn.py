"""Read-only first-turn accounting for paired native desktop observations.

Only safe aggregate fields leave this module. Agent usage is a subset of totals.
The cold estimate adds back only the parent thread's first cached request.
"""

from __future__ import annotations

import re
from typing import Any

from atr.delivery_metrics import COUNTERS, diagnostics_valid, noncached
from scripts.desktop_contrasts import _bill, _covered_calls
from scripts.desktop_study import _require_diagnostics, _summary

Row = dict[str, Any]
_ARMS = ("off", "auto")


def _parent(turn: Row) -> Row:
    child = turn.get("agent_usage")
    if child is None and turn.get("agents") == 0:
        child = dict.fromkeys(COUNTERS, 0)
    if (
        not isinstance(child, dict)
        or type(turn.get("agent_noncached")) is not int
        or noncached(child) != turn["agent_noncached"]
    ):
        raise ValueError("invalid child bill")
    usage = turn["usage"]
    parent = {k: usage[k] - child[k] for k in COUNTERS}
    noncached(parent)
    return parent


def _paid(meter: Row) -> bool:
    if not _bill(meter):
        return False
    try:
        for t in meter["turns"]:
            _parent(t)
        for block in [meter, *meter["turns"]]:
            if (
                type(block["noncached"]) is not int
                or block["noncached"] <= 0
                or block["uncached_input"] != block["noncached"] - block["usage"]["output_tokens"]
            ):
                return False
        return bool(
            type(meter["agent_noncached"]) is int
            and meter["agent_noncached"] == sum(t["agent_noncached"] for t in meter["turns"])
        )
    except (KeyError, TypeError, ValueError):
        return False


def _cache_known(meter: Row) -> bool:
    turn = meter["turns"][0]
    gross, hit = turn.get("first_request_input"), turn.get("first_request_cached")
    parent = _parent(turn)
    return (
        type(gross) is int
        and 0 < gross <= parent["input_tokens"]
        and type(hit) is int
        and 0 <= hit <= min(gross, parent["cached_input_tokens"])
        and gross - hit <= parent["input_tokens"] - parent["cached_input_tokens"]
        and type(meter.get("cold_start_estimate")) is int
        and meter["cold_start_estimate"] == meter["noncached"] + hit
    )


def _grades_match(row: Row) -> bool:
    checks = row["checks"]
    if not diagnostics_valid(_require_diagnostics(row)) or not checks:
        return False
    observed = 0
    for i, g in enumerate(row["by_turn"], 1):
        scores = [v for name, v in checks.items() if name.startswith(f"{i}.")]
        if (
            not scores
            or any(type(v) is not bool for v in scores)
            or type(g["possible"]) is not int
            or g["possible"] != len(scores)
            or type(g["correct"]) is not int
            or g["correct"] != sum(scores)
            or g["passed"] is not all(scores)
        ):
            return False
        observed += len(scores)
    return observed == len(checks)


def _first(row: Row) -> Row:
    """Project the original grade and completed bill to the first turn only."""
    t = row["meter"]["turns"][0]
    diagnostics = {}
    for key, value in row.get("diagnostics", {}).items():
        marker = re.search(r"_t(\d+)(?:_|$)", key)
        if (int(marker[1]) if marker else len(row["by_turn"])) == 1:
            diagnostics[key] = value
    return dict(
        name="first_" + row["name"],
        trial=row["trial"],
        assignment=row["assignment"],
        checks={k: v for k, v in row["checks"].items() if k.startswith("1.")},
        by_turn=row["by_turn"][:1],
        diagnostics=diagnostics,
        meter=dict(
            t,
            complete=True,
            turns=[t],
            cold_start_estimate=t["noncached"] + t["first_request_cached"],
        ),
    )


def _incomplete() -> Row:
    return dict(
        verdict="incomplete",
        saving=None,
        cold_saving=None,
        followup_saving=None,
        quality_gain=None,
        completion_gain=None,
        saving_per_success=None,
    )


def _contrast(group: dict[str, list[Row]], *, comparable: bool) -> Row:
    result = dict(comparable=False, first=_incomplete(), delivery=_incomplete())
    if not comparable:
        return result
    delivery = _summary(group["off"], group["auto"])
    if delivery["verdict"] == "incomplete":
        return result
    first = _summary(*([_first(row) for row in group[arm]] for arm in _ARMS))
    if first["verdict"] == "incomplete":
        return result
    for arm in _ARMS:
        turns = [r["meter"]["turns"][0] for r in group[arm]]
        summary = first[arm]
        gross = sum(t["first_request_input"] for t in turns)
        cached = sum(t["first_request_cached"] for t in turns)
        summary.update(
            first_request_input=gross,
            first_request_cached=cached,
            first_request_uncached=gross - cached,
            remaining_uncached_input=summary["uncached_input"] - (gross - cached),
        )
        for scope in (delivery[arm], summary):
            scope["output_tokens"] = scope["usage"]["output_tokens"]
            scope["parent_noncached"] = scope["noncached"] - scope["agent_noncached"]
    first["delta_auto_minus_off"] = {
        field: first["auto"][field] - first["off"][field]
        for field in (
            "first_request_input",
            "first_request_cached",
            "first_request_uncached",
            "remaining_uncached_input",
            "uncached_input",
            "output_tokens",
            "parent_noncached",
            "agent_noncached",
            "noncached",
            "cold_start",
        )
    }
    return dict(comparable=True, first=first, delivery=delivery)


def _audit(row: Row, arm: str) -> tuple[list[str], int | None]:
    meter = row.get("meter")
    if not isinstance(meter, dict) or not _paid(meter):
        return ["unverified_bill"], None
    problems: list[str] = []
    try:
        binding = row["assignment"]
        guides = binding["guide_events"]
        if (
            binding.get("isolated") is not True
            or binding.get("prompts_matched") is not True
            or not guides
            or any(g is not (arm == "auto") for g in guides)
        ):
            problems.append("assignment")
        operations = row["local_operations"]
        blocks = [meter, *meter["turns"]]
        if not isinstance(operations, list):
            problems.append("missing_operations")
        elif arm == "off":
            if (
                operations
                or row.get("submit_receipts")
                or any(
                    t.get("atr_mcp") or t.get("workbench_calls") or t.get("workbench_help")
                    for t in blocks
                )
            ):
                problems.append("native_contamination")
        else:
            # A live routing veto is part of the assignment. A withheld intervention is not.
            if any(t.get("atr_mcp") for t in blocks):
                problems.append("unexpected_atr_mcp")
            if not _covered_calls(meter, len(operations)):
                problems.append("workbench_receipt_mismatch")
            if any(e["outcome"] not in ("computed", "failed", "direct") for e in operations):
                problems.append("unexpected_operation_outcome")
        if not _cache_known(meter):
            problems.append("unverified_first_request")
        if len(meter["turns"]) != len(row["by_turn"]) or not _grades_match(row):
            problems.append("inconsistent_grade")
        for i, t in enumerate(meter["turns"]):
            trigger = "app_tool_send_message" if i else "app_tool_create_thread"
            if t.get("turn_trigger") not in (None, trigger):
                problems.append("unexpected_trigger")
                break
    except (TypeError, KeyError, ValueError, AttributeError):
        problems.append("invalid_observation")
    return problems, meter["noncached"]


def summarize(rows: dict[str, list[Row]]) -> Row:
    """Analyze all off/auto attempts once. An optional minus arm is excluded by design."""
    if not set(rows) <= {"off", "auto", "minus"}:
        raise ValueError("unknown desktop arm")
    pairs: dict[tuple[str, int], dict[str, Row]] = {}
    for arm in _ARMS:
        for row in rows.get(arm, []):
            name, trial = row.get("name"), row.get("trial")
            if (
                not isinstance(name, str)
                or not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", name)
                or type(trial) is not int
            ):
                raise ValueError("invalid desktop task or trial")
            group = pairs.setdefault((name, trial), {})
            if arm in group:
                raise ValueError("duplicate arm for desktop task and trial")
            group[arm] = row
    if not pairs:
        raise ValueError("no paired desktop observations")
    comparisons = []
    known_spent = 0
    complete = True
    for (name, trial), pair in sorted(pairs.items()):
        problems = {}
        amounts: dict[str, int | None] = {}
        for arm in _ARMS:
            if arm in pair:
                issues, paid = _audit(pair[arm], arm)
            else:
                issues, paid = ["missing_arm"], None
            if issues:
                problems[arm] = issues
            amounts[arm] = paid
            if paid is None:
                complete = False
            else:
                known_spent += paid
        comparison = _contrast({k: [v] for k, v in pair.items()}, comparable=not problems)
        if not problems and not comparison["comparable"]:
            problems["pair"] = ["incompatible_controls_or_grades"]
        comparisons.append(
            dict(name=name, trial=trial, problems=problems, noncached=amounts, **comparison)
        )
    overall = _contrast(rows, comparable=all(p["comparable"] for p in comparisons))
    return dict(
        overall=overall,
        pairs=comparisons,
        known_spent=known_spent,
        spent=known_spent if complete else None,
    )
