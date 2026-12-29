"""Replay host grades and receipts. No new model calls or synthetic savings."""

import json
from pathlib import Path

import pytest

from atr.bottlenecks import diagnose
from scripts.desktop_study import _summary


def pair(batch="ledger-g", index=1):
    path = Path(__file__).resolve().parents[1] / "docs" / f"desktop-start-{batch}.json"
    rows = json.loads(path.read_bytes())["rows"]
    return rows["off"][index], rows["auto"][index]


def test_saved_delivery_must_still_surface_a_first_turn_loss():
    off, auto = pair()
    assert _summary([off], [auto])["saving"] > 0
    result = diagnose(off, auto)
    assert "first_overrun" in result["flags"]
    assert result["first_delta"] == -3987
    assert result["delivery_delta"] == 5898 and result["followup_delta"] == 9885
    assert "quality_ceiling" in result["flags"]
    assert "repeated_operations" not in result["flags"]


def test_zero_index_trial_is_accepted():
    off, auto = pair()
    off["trial"] = auto["trial"] = 0
    assert diagnose(off, auto)["trusted"]


@pytest.mark.parametrize("outcome", ["direct", "failed"])
def test_only_bypassed_or_failed_calls_cannot_claim_adoption(outcome):
    off, auto = pair("ledger-g", 0)
    auto["local_operations"] = [dict(turn=1, operation="sql.inspect", outcome=outcome)]
    assert "no_operation" in diagnose(off, auto)["flags"]


def test_same_score_must_not_hide_a_lost_check():
    off, auto = pair()
    for row, key in [(off, "1.projects_empty"), (auto, "1.projects_sparse")]:
        row["checks"][key] = False
        row["by_turn"][0].update(correct=19, passed=False)
    assert _summary([off], [auto])["quality_gain"] == 0
    result = diagnose(off, auto)
    assert "quality_regression" in result["flags"]
    assert result["checks_lost"] == result["checks_gained"] == 1
    assert "quality_ceiling" not in result["flags"]


def test_diagnostics_count_even_when_field_checks_are_perfect():
    off, auto = pair()
    for r in (off, auto):
        r["diagnostics"] = {"PRIVATE": r is off}
        r["required_diagnostics"] = ["PRIVATE"]
    result = diagnose(off, auto)
    assert {"quality_regression", "completion_regression", "incomplete_delivery"} <= set(
        result["flags"]
    )
    assert result["diagnostics_lost"] == 1 and result["checks_lost"] == 0
    assert not result["auto_passed"] and result["off_passed"]
    assert "PRIVATE" not in json.dumps(result)


def test_cache_does_not_hide_which_direction_was_observed():
    result = diagnose(*pair("ledger-f", 2))
    assert {"first_overrun", "delivery_overrun", "cache_reversal"} <= set(result["flags"])
    assert result["cache_delta"] == 16896
    assert result["first_delta"] == -7903 and result["first_cold_delta"] == 8993
    assert result["delivery_delta"] == -7611 and result["delivery_cold_delta"] == 9285
    assert result["input_delta"] == -8938 and result["output_delta"] == 1327


def test_later_round_can_regress_even_if_followups_together_cost_less():
    off, auto = pair("main", 1)
    # Sensitivity test only: extend the last response by 10k output tokens.
    meter = auto["meter"]
    for block in (meter, meter["turns"][-1]):
        block["usage"]["output_tokens"] += 10000
        block["noncached"] += 10000
    meter["cold_start_estimate"] += 10000
    result = diagnose(off, auto)
    assert result["followup_delta"] > 0
    assert result["worst_followup_delta"] == -625
    assert "turn_overrun" in result["flags"] and "followup_overrun" not in result["flags"]


def test_failed_tool_still_identified_when_both_deliveries_pass():
    result = diagnose(*pair("bounded", 0))
    assert result["auto_passed"] and result["off_passed"]
    assert result["workbench_failures"] == 1 and result["workbench_help"] == 2
    assert "workbench_failures" in result["flags"]


def test_child_overrun_repeated_work_and_absent_operations_are_distinct():
    result = diagnose(*pair("challenge", 0))
    assert {"agent_reversal", "repeated_operations", "first_overrun"} <= set(result["flags"])
    assert result["first_agent_delta"] == -18939 and result["first_parent_delta"] == 5199
    assert result["first_repeated_operations"] == 3 and result["repeated_operations"] == 8
    assert result["command_failures"] == 2 and result["extra_failures"] == 0
    direct = diagnose(*pair("ledger-f", 1))
    assert {"no_operation", "command_failures", "extra_failures"} <= set(direct["flags"])
    assert direct["command_failures"] == 5 and direct["extra_failures"] == 1


@pytest.mark.parametrize(
    "tag",
    ["ledger-f", "ledger-g", "ledger-h", "main", "reverse", "preview", "challenge", "bounded"],
)
def test_all_real_pairs_return_bounded_numeric_projections(tag):
    path = Path(__file__).resolve().parents[1] / "docs" / f"desktop-start-{tag}.json"
    rows = json.loads(path.read_bytes())["rows"]
    for off, auto in zip(rows["off"], rows["auto"], strict=True):
        before = json.dumps([off, auto])
        result = diagnose(off, auto)
        assert (
            result["trusted"]
            and result["delivery_delta"] == off["meter"]["noncached"] - auto["meter"]["noncached"]
        )
        assert json.dumps([off, auto]) == before
        assert all(type(v) in (int, bool) for k, v in result.items() if k != "flags")
        assert off["name"] not in json.dumps(result) and len(json.dumps(result)) < 2048


@pytest.mark.parametrize(
    "corrupt",
    [
        lambda r: r.update(trial=10),
        lambda r: r.pop("required_diagnostics"),
        lambda r: r["assignment"].update(guide_events=[False]),
        lambda r: r["meter"].update(complete=False),
        lambda r: r["meter"].update(noncached=0),
        lambda r: r["meter"].update(receipts=1, last_usage_checks=1),
        lambda r: r["meter"].pop("commands"),
        lambda r: r["meter"]["turns"][1].update(model="other"),
        lambda r: r["meter"]["turns"][0].pop("agent_usage"),
        lambda r: r["meter"]["turns"][0].update(first_request_cached=-1),
        lambda r: r["meter"]["turns"][1].update(done=False),
        lambda r: r["meter"]["turns"][1].pop("workbench_unknown"),
        lambda r: r["meter"].update(agent_noncached=0),
        lambda r: r["by_turn"][0].update(passed=False),
        lambda r: r["local_operations"][0].update(turn=True),
        lambda r: r["checks"].update({"3.unknown": True}),
    ],
)
def test_incomplete_or_mismatched_evidence_never_looks_favorable(corrupt):
    off, auto = pair()
    corrupt(auto)
    assert diagnose(off, auto) == {"trusted": False, "flags": ["evidence_gap"]}
