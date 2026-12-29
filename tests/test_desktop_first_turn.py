"""Check consumer-visible first-turn accounting against the archived desktop runs."""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest


def _rows(*batches: str) -> dict[str, list[dict[str, Any]]]:
    root = Path(__file__).parents[1] / "docs"
    rows: dict[str, list[dict[str, Any]]] = {"off": [], "auto": [], "minus": []}
    for batch in batches:
        record = json.loads((root / f"desktop-workflows-{batch}.json").read_bytes())
        for arm, entries in record["rows"].items():
            rows[arm].extend(entries)
    return rows


def test_five_real_pairs_decompose_the_regression_without_double_billing() -> None:
    from scripts.desktop_first_turn import summarize

    rows = _rows("main", "precision", "repeat", "confirm")
    rows["auto"].reverse()
    rows["off"][0].update(id="PRIVATE_THREAD", dir="PRIVATE_FOLDER")
    original = deepcopy(rows)
    result = summarize(rows)
    assert rows == original
    assert result["spent"] == result["known_spent"] == 488041
    assert len(result["pairs"]) == 5 and all(p["comparable"] for p in result["pairs"])
    first = result["overall"]["first"]
    assert first["saving"] == pytest.approx(-6049 / 155686)
    assert first["cold_saving"] == pytest.approx(1 - 161735 / 184358)
    assert first["off"]["noncached"] == 155686
    assert first["auto"]["noncached"] == 161735
    assert first["off"]["first_request_cached"] == 28672
    assert first["auto"]["first_request_cached"] == 0
    assert first["off"]["first_request_uncached"] == 80145
    assert first["auto"]["remaining_uncached_input"] == 37295
    assert first["off"]["agent_noncached"] == 24690
    assert first["auto"]["agent_noncached"] == 14331
    assert first["auto"]["uncached_input"] == 148122
    assert first["auto"]["output_tokens"] == 13613
    assert first["off"]["correct"] == first["auto"]["possible"] == 149
    assert first["completion_gain"] == first["quality_gain"] == 0
    delivery = result["overall"]["delivery"]
    assert delivery["saving"] == pytest.approx(1 - 220927 / 267114)
    assert delivery["followup_saving"] == pytest.approx(1 - 59192 / 111428)
    assert delivery["auto"]["passed"] == 5 and delivery["off"]["possible"] == 1965
    assert "PRIVATE" not in json.dumps(result, allow_nan=False)


def test_delivery_failures_remain_billed_and_first_turn_grades_are_separate() -> None:
    from scripts.desktop_first_turn import summarize

    rows = _rows("main")
    lost = rows["auto"][0]
    key = next(k for k in lost["checks"] if k.startswith("2."))
    lost["checks"][key] = False
    lost["by_turn"][1]["passed"] = False
    lost["by_turn"][1]["correct"] -= 1
    result = summarize(rows)
    assert result["overall"]["first"]["auto"]["passed"] == 2
    assert result["overall"]["delivery"]["auto"]["per_success"] == 102665
    assert result["overall"]["delivery"]["completion_gain"] == -0.5
    assert result["overall"]["delivery"]["quality_gain"] == pytest.approx(-1 / 1056)
    failed = next(p for p in result["pairs"] if p["name"] == lost["name"])
    assert failed["delivery"]["auto"]["per_success"] is None
    assert failed["delivery"]["saving_per_success"] is None


@pytest.mark.parametrize(
    "change",
    [
        "mixed",
        "prompts",
        "agent",
        "receipt",
        "counter",
        "total",
        "trigger",
        "model",
        "first_hit",
        "first_input",
        "cold",
        "precision",
        "grade",
        "miss",
        "mcp",
        "call",
    ],
)
def test_bad_evidence_blocks_the_aggregate_not_other_attempts(change: str) -> None:
    from scripts.desktop_first_turn import summarize

    rows = _rows("main")
    row = rows["off"][0]
    m = row["meter"]
    t = m["turns"][0]
    if change == "mixed":
        row["assignment"]["guide_events"].append(True)
    elif change == "prompts":
        row["assignment"]["prompts_matched"] = False
    elif change == "agent":
        t["agent_noncached"] += 1
    elif change == "receipt":
        m["turns"][-1]["last_usage_checks"] -= 1
    elif change == "counter":
        t["usage"]["output_tokens"] += 2
    elif change == "total":
        m["noncached"] += 1
    elif change == "trigger":
        m["turns"][-1]["turn_trigger"] = None
    elif change == "model":
        t["model"] = "other"
    elif change == "first_hit":
        t.pop("first_request_cached")
    elif change == "first_input":
        t["first_request_input"] = t["uncached_input"]
    elif change == "cold":
        m["cold_start_estimate"] += 10
    elif change == "precision":
        row["required_diagnostics"] = ["missing"]
    elif change == "grade":
        row["by_turn"][0]["correct"] -= 1
    elif change == "miss":
        rows["off"].pop(0)
    elif change == "mcp":
        t["atr_mcp"] = 1
    elif change == "call":
        rows["auto"][0]["meter"]["workbench_calls"] += 1
    result = summarize(rows)
    assert not result["overall"]["comparable"]
    assert result["overall"]["first"]["saving"] is None
    assert result["overall"]["delivery"]["saving"] is None
    invalid = next(pair for pair in result["pairs"] if pair["name"] == row["name"])
    assert not invalid["comparable"] and invalid["problems"]
    assert sum(p["comparable"] for p in result["pairs"]) == 1
    if change in ("receipt", "counter", "total", "agent", "miss"):
        assert result["spent"] is None and result["known_spent"] == 152398
    else:
        assert result["spent"] == result["known_spent"] == 233430


def test_duplicate_trials_are_rejected_even_if_metadata_differs() -> None:
    from scripts.desktop_first_turn import summarize

    rows = _rows("repeat")
    rows["auto"].append(dict(rows["auto"][0], id="second-copy"))
    with pytest.raises(ValueError):
        summarize(rows)


def test_missing_child_breakdown_is_unknown_even_if_the_aggregate_looks_good() -> None:
    from scripts.desktop_first_turn import summarize

    rows = _rows("repeat")
    turn = rows["auto"][0]["meter"]["turns"][0]
    assert turn["agent_noncached"] > 0
    del turn["agent_usage"]
    result = summarize(rows)
    assert not result["overall"]["comparable"]
    assert result["spent"] is None and result["known_spent"] == 51470


def test_policy_fallback_keeps_the_assigned_attempt_but_ablation_is_not_auto() -> None:
    from scripts.desktop_first_turn import summarize

    rows = _rows("repeat")
    event = rows["auto"][0]["local_operations"][0]
    event["outcome"] = "direct"
    rows["auto"][0]["meter"]["workbench_failures"] += 1
    result = summarize(rows)
    assert result["overall"]["comparable"] and result["spent"] == 90330
    event["outcome"] = "withheld"
    result = summarize(rows)
    assert not result["overall"]["comparable"] and result["spent"] == 90330


def test_first_turn_diagnostic_failure_is_never_treated_as_a_completed_task() -> None:
    from scripts.desktop_first_turn import summarize

    rows = _rows("main")
    for arm in ("off", "auto"):
        row = rows[arm][0]
        row["required_diagnostics"] = ["oracle_t1_precision"]
        row["diagnostics"] = {"oracle_t1_precision": arm == "off"}
    result = summarize(rows)
    for scope in ("first", "delivery"):
        assert result["overall"][scope]["completion_gain"] == -0.5
        assert result["overall"][scope]["quality_gain"] == 0
    assert result["overall"]["first"]["auto"]["per_success"] == 71186
