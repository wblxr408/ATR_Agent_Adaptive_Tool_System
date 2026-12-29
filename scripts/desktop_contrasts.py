"""Audit whole-delivery contrasts for paired off, full and withheld desktop runs."""

from __future__ import annotations

from typing import Any

from atr.delivery_metrics import COUNTERS, noncached
from atr.desktop_trial import OPERATIONS
from scripts.desktop_study import report

Row = dict[str, Any]
_ARMS = ("off", "auto", "minus")


def _bill(meter: Row) -> bool:
    """Check cumulative and per-turn charges. The desktop meter already rolls up children."""
    try:
        turns = meter["turns"]
        if not turns or meter["complete"] is not True or meter.get("issues"):
            return False
        for block in [meter, *turns]:
            receipts = block["receipts"]
            if (
                type(receipts) is not int
                or receipts <= 0
                or type(block["last_usage_checks"]) is not int
                or block["last_usage_checks"] != receipts
                or block["noncached"] != noncached(block["usage"])
            ):
                return False
        return (
            all(t["done"] is True and t["turn"] == i for i, t in enumerate(turns, 1))
            and meter["receipts"] == sum(t["receipts"] for t in turns)
            and all(meter["usage"][k] == sum(t["usage"][k] for t in turns) for k in COUNTERS)
        )
    except (KeyError, ValueError, TypeError):
        return False


def _cold(meter: Row) -> int | None:
    """Only the first request of the parent thread is adjusted in this sensitivity."""
    first = meter["turns"][0]
    hit = first.get("first_request_cached")
    if type(hit) is not int or not 0 <= hit <= first["usage"]["cached_input_tokens"]:
        return None
    expected = meter["noncached"] + hit
    return expected if expected == meter.get("cold_start_estimate") else None


def _covered_calls(meter: Row, available: int) -> bool:
    """A compound command may hide invocations, never invent extra local receipts."""
    total = meter.get("workbench_calls")
    if type(total) is not int or not 0 <= total <= available:
        return False
    turns = meter.get("turns", [])
    if not any("workbench_calls" in t for t in turns):
        return True  # Older observations only expose the consolidated lower bound.
    counts = [t.get("workbench_calls") for t in turns]
    return all(type(n) is int and n >= 0 for n in counts) and sum(counts) == total


def _validated(row: Row, arm: str, target: str, problems: list[str]) -> Row:
    meter = row["meter"]
    if not _bill(meter):
        problems.append("unverified_bill")
        meter = dict(meter, complete=False)
    else:
        meter = dict(meter, cold_start_estimate=_cold(meter))
    binding = row.get("assignment", {})
    guides = binding.get("guide_events")
    if (
        binding.get("isolated") is not True
        or binding.get("prompts_matched") is not True
        or not guides
        or not all(g is (arm != "off") for g in guides)
    ):
        problems.append("assignment")
    if not row.get("by_turn") or len(row["by_turn"]) != len(meter.get("turns", [])):
        problems.append("turn_count")
    operations = row.get("local_operations")
    if not isinstance(operations, list):
        problems.append("missing_operations")
    elif arm == "off":
        if (
            operations
            or any(
                t.get("atr_mcp") or t.get("workbench_calls") or t.get("workbench_help")
                for t in [meter, *meter.get("turns", [])]
            )
            or row.get("submit_receipts")
        ):
            problems.append("native_contamination")
    else:
        if any(t.get("atr_mcp") for t in [meter, *meter.get("turns", [])]):
            problems.append("unexpected_atr_mcp")
        if not _covered_calls(meter, len(operations)):
            problems.append("workbench_receipt_mismatch")
        for event in operations:
            operation, outcome = event["operation"], event["outcome"]
            suppressed = arm == "minus" and operation == target
            if (suppressed and outcome != "withheld") or (
                not suppressed and outcome not in ("computed", "failed")
            ):
                problems.append("unexpected_operation_outcome")
                break
    return dict(row, meter=meter, assignment=dict(isolated=not problems))


def _count(row: Row, target: str, outcome: str) -> int:
    return sum(
        e["operation"] == target and e["outcome"] == outcome
        for e in row.get("local_operations") or []
    )


def _comparable(group: dict[str, Row], control: str) -> bool:
    return (
        control in group
        and "auto" in group
        and report([group[control]], [group["auto"]])["overall"]["verdict"] != "incomplete"
    )


def _contrast(control: str, baseline: list[Row], auto: list[Row]) -> Row:
    # report names the reference arm "off". Preserve the actual treatment label.
    result = report(baseline, auto)
    if control != "off":
        for summary in [result["overall"], *result["tasks"].values()]:
            summary[control] = summary.pop("off")
    return {"overall": result["overall"], "tasks": result["tasks"]}


def summarize(rows: dict[str, list[Row]], withheld: dict[str, str]) -> Row:
    """Compare complete trials without assigning any fraction of a bill to an invocation.

    Isolation and grades apply independently to the two contrasts. Never select
    successful observations to salvage an otherwise unidentifiable aggregate.
    """
    if (
        set(rows) != set(_ARMS)
        or not withheld
        or any(op not in OPERATIONS for op in withheld.values())
    ):
        raise ValueError("Expected three arms and a single supported intervention per task")
    index: dict[tuple[str, int], dict[str, Row]] = {}
    for arm in _ARMS:
        for row in rows[arm]:
            key = row["name"], row["trial"]
            if key[0] not in withheld or type(key[1]) is not int:
                raise ValueError("Unknown task or invalid trial number")
            group = index.setdefault(key, {})
            if arm in group:
                raise ValueError("Duplicate arm for task and trial")
            group[arm] = row
    if {name for name, _ in index} != set(withheld):
        raise ValueError("No observations for a declared task")

    groups: dict[str, list[Row]] = {arm: [] for arm in _ARMS}
    pairs = []
    known_spent = 0
    complete = True
    for (name, trial), group in sorted(index.items()):
        target = withheld[name]
        problems: dict[str, list[str]] = {arm: [] for arm in _ARMS}
        clean = {}
        for arm in _ARMS:
            if arm not in group:
                problems[arm].append("missing_arm")
                complete = False
                continue
            clean[arm] = _validated(group[arm], arm, target, problems[arm])
            bill = clean[arm]["meter"]
            if bill["complete"]:
                known_spent += bill["noncached"]
            else:
                complete = False

        attempted = _count(group.get("minus", {}), target, "withheld")
        computed = _count(group.get("auto", {}), target, "computed")
        if "minus" in clean and not (attempted and computed):
            problems["minus"].append("no_observed_intervention")
            clean["minus"]["assignment"]["isolated"] = False
        for arm, entry in clean.items():
            groups[arm].append(entry)

        native_ok = _comparable(clean, "off")
        identified = _comparable(clean, "minus")
        for arm, ok in [("off", native_ok), ("minus", identified)]:
            if not ok and not problems[arm] and not problems["auto"]:
                problems[arm].append("incompatible_controls_or_grades")
        pairs.append(
            dict(
                name=name,
                trial=trial,
                withheld=target,
                withheld_calls=attempted,
                computed_calls=computed,
                native_comparable=native_ok,
                identified=identified,
                problems={k: v for k, v in problems.items() if v},
            )
        )
    native = _contrast("off", groups["off"], groups["auto"])
    partial = _contrast("minus", groups["minus"], groups["auto"])
    arms = {a: native["overall"][a] for a in ("off", "auto")}
    arms["minus"] = partial["overall"]["minus"]
    return dict(
        arms=arms,
        spent=known_spent if complete else None,
        known_spent=known_spent,
        pairs=pairs,
        off_to_auto=native,
        minus_to_auto=partial,
    )
