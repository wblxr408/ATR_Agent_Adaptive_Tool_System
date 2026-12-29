"""Three-arm observations are billed once, including failures and unidentifiable trials."""

import json
from copy import deepcopy

import pytest


def observation(arm, tokens, op="split", name="feature", trial=1):
    def turn(i, cost, cached):
        return dict(
            done=True,
            turn=i,
            model="gpt-6.3-astra",
            effort="ultra",
            turn_trigger="app_tool_create_thread" if i == 1 else "app_tool_send_message",
            usage=dict(
                input_tokens=cost + cached - 5,
                cached_input_tokens=cached,
                output_tokens=5,
                reasoning_output_tokens=0,
                cache_write_input_tokens=0,
            ),
            noncached=cost,
            receipts=2,
            last_usage_checks=2,
            first_request_input=cached + 10,
            first_request_cached=cached,
        )

    ops = {
        "off": [],
        "auto": [dict(operation=op, outcome="computed")],
        "minus": [dict(operation=op, outcome="withheld")] * 2,
    }[arm]
    first = {"off": 10, "auto": 60, "minus": 20}[arm]
    return dict(
        name=name,
        trial=trial,
        checks={"1.delivery": True, "2.delivery": True},
        by_turn=[dict(passed=True, correct=1, possible=1) for _ in range(2)],
        diagnostics={"precision": True},
        required_diagnostics=["precision"],
        local_operations=ops,
        assignment=dict(isolated=True, prompts_matched=True, guide_events=[arm != "off"]),
        meter=dict(
            complete=True,
            issues=[],
            atr_mcp=0,
            workbench_calls=int(bool(ops)),  # Compound commands can issue multiple calls.
            receipts=4,
            last_usage_checks=4,
            turns=[turn(1, tokens - 20, first), turn(2, 20, 30)],
            usage=dict(
                input_tokens=tokens + first + 20,
                cached_input_tokens=first + 30,
                output_tokens=10,
                reasoning_output_tokens=0,
                cache_write_input_tokens=0,
            ),
            agent_noncached=12,
            noncached=tokens,
            cold_start_estimate=tokens + first,
        ),
        id="PRIVATE_THREAD",
        dir="PRIVATE_PATH",
    )


def fixture():
    return {arm: [observation(arm, n)] for arm, n in [("off", 100), ("auto", 80), ("minus", 120)]}


def test_complete_cost_includes_full_arm_exactly_once_and_respects_frozen_grades():
    from scripts.desktop_contrasts import summarize

    rows = fixture()
    rows["off"][0]["checks"]["2.delivery"] = False
    rows["off"][0]["by_turn"][1].update(passed=False, correct=0)
    rows["minus"][0]["diagnostics"]["precision"] = False
    before = deepcopy(rows)
    out = summarize(rows, {"feature": "split"})
    assert rows == before
    assert out["spent"] == out["known_spent"] == 300
    native = out["off_to_auto"]["overall"]
    assert native["saving"] == pytest.approx(0.2)
    assert native["completion_gain"] == 1 and native["quality_gain"] == 0.5
    assert native["cold_saving"] == pytest.approx(1 - 140 / 110)
    assert native["followup_saving"] == 0
    effect = out["minus_to_auto"]["tasks"]["feature"]
    assert effect["minus"]["passed"] == 0 and effect["minus"]["turns_passed"] == 1
    assert effect["completion_gain"] == 1 and effect["quality_gain"] == 0
    assert effect["saving"] == pytest.approx(1 / 3)
    assert effect["cold_saving"] == 0
    assert out["pairs"][0]["withheld_calls"] == 2
    assert "PRIVATE" not in json.dumps(out, allow_nan=False)


@pytest.mark.parametrize("broken", ["no_attempt", "no_result", "also_computed", "other_target"])
def test_unexercised_or_contaminated_intervention_has_no_measured_effect(broken):
    from scripts.desktop_contrasts import summarize

    rows = fixture()
    if broken == "no_attempt":
        rows["minus"][0]["local_operations"] = []
    elif broken == "no_result":
        rows["auto"][0]["local_operations"][0]["outcome"] = "failed"
    else:
        action = (
            ("split", "computed") if broken == "also_computed" else ("delivery.holm", "withheld")
        )
        rows["minus"][0]["local_operations"].append(dict(operation=action[0], outcome=action[1]))
    out = summarize(rows, {"feature": "split"})
    assert out["minus_to_auto"]["overall"]["saving"] is None
    assert out["minus_to_auto"]["overall"]["verdict"] == "incomplete"
    assert not out["pairs"][0]["identified"]
    assert out["off_to_auto"]["overall"]["saving"] == pytest.approx(0.2)
    assert out["spent"] == 300


def test_mixed_trials_never_drop_a_loss_or_a_missing_bill():
    from scripts.desktop_contrasts import summarize

    rows = fixture()
    for arm, n in [("off", 80), ("minus", 75), ("auto", 120)]:
        rows[arm].append(observation(arm, n, "delivery.holm", "experiment", trial=2))
    rows["auto"][-1]["diagnostics"]["precision"] = False
    rows["minus"].reverse()
    ops = {"feature": "split", "experiment": "delivery.holm"}
    out = summarize(rows, ops)
    assert out["spent"] == 575
    assert out["arms"]["auto"]["passed"] == 1
    assert out["arms"]["auto"]["per_success"] == 200
    assert out["minus_to_auto"]["overall"]["auto"]["attempts"] == 2
    assert out["minus_to_auto"]["overall"]["saving"] == pytest.approx(1 - 200 / 195)
    rows["auto"][-1]["meter"]["last_usage_checks"] -= 1
    missing = summarize(rows, ops)
    assert missing["spent"] is None and missing["known_spent"] == 455
    assert missing["minus_to_auto"]["overall"]["saving"] is None
    assert missing["off_to_auto"]["overall"]["verdict"] == "incomplete"
    assert missing["off_to_auto"]["tasks"]["feature"]["saving"] == pytest.approx(0.2)


@pytest.mark.parametrize("bad", ["control", "prompts", "guide", "usage", "turn", "atr", "native"])
def test_off_arm_contamination_does_not_license_a_native_claim(bad):
    from scripts.desktop_contrasts import summarize

    rows = fixture()
    a = rows["off"][0]
    if bad == "control":
        a["meter"]["turns"][1]["effort"] = "high"
    elif bad == "prompts":
        a["assignment"]["prompts_matched"] = False
    elif bad == "guide":
        a["assignment"]["guide_events"].append(True)
    elif bad == "usage":
        a["meter"]["usage"]["input_tokens"] += 1
    elif bad == "turn":
        a["meter"]["turns"][0]["receipts"] -= 1
    elif bad == "atr":
        a["local_operations"] = [dict(operation="split", outcome="computed")]
    else:
        a["meter"]["workbench_calls"] = 1
    out = summarize(rows, {"feature": "split"})
    assert out["off_to_auto"]["overall"]["saving"] is None
    assert out["spent"] == (None if bad in {"usage", "turn"} else 300)
    assert out["minus_to_auto"]["overall"]["saving"] == pytest.approx(1 / 3)


def test_duplicate_observation_cannot_double_bill():
    from scripts.desktop_contrasts import summarize

    rows = fixture()
    rows["auto"] *= 2
    with pytest.raises(ValueError):
        summarize(rows, {"feature": "split"})


def test_missing_arm_or_unknown_cold_start_is_never_estimated_as_zero():
    from scripts.desktop_contrasts import summarize

    rows = fixture()
    rows["minus"].clear()
    rows["off"][0]["meter"]["cold_start_estimate"] += 1
    result = summarize(rows, {"feature": "split"})
    assert result["spent"] is None and result["known_spent"] == 180
    assert result["off_to_auto"]["overall"]["saving"] == pytest.approx(0.2)
    assert result["off_to_auto"]["overall"]["cold_saving"] is None
    assert result["minus_to_auto"]["overall"]["saving"] is None
    assert result["pairs"][0]["problems"]["minus"] == ["missing_arm"]


@pytest.mark.parametrize("op", ["cost.units", "delivery.costs", "panel.maxT", "sql.check"])
def test_workbench_contrasts_are_available_beyond_first_two_experiments(op):
    from scripts.desktop_contrasts import summarize

    rows = {
        arm: [observation(arm, n, op)] for arm, n in [("off", 110), ("auto", 90), ("minus", 150)]
    }
    report = summarize(rows, {"feature": op})
    assert report["pairs"][0]["identified"]
    assert report["minus_to_auto"]["overall"]["saving"] == pytest.approx(0.4)


def test_inconsistent_native_summary_does_not_hide_observed_tool_use():
    from scripts.desktop_contrasts import summarize

    rows = fixture()
    rows["off"][0]["meter"]["turns"][1]["atr_mcp"] = 1
    result = summarize(rows, {"feature": "split"})
    assert result["off_to_auto"]["overall"]["saving"] is None
    assert result["pairs"][0]["problems"]["off"] == ["native_contamination"]


@pytest.mark.parametrize("arm", ["auto", "minus"])
@pytest.mark.parametrize(
    "issue",
    ["mcp", "turn_mcp", "uncovered", "turns_over", "turns_under", "negative", "non_integer"],
)
def test_extra_treatment_activity_cannot_support_a_savings_claim(arm, issue):
    from scripts.desktop_contrasts import summarize

    rows = fixture()
    item = rows[arm][0]
    meter = item["meter"]
    first, second = meter["turns"]
    first["workbench_calls"], second["workbench_calls"] = 0, 1
    if issue == "mcp":
        meter["atr_mcp"] = 9
    elif issue == "turn_mcp":
        second["atr_mcp"] = 1
    elif issue == "uncovered":
        meter["workbench_calls"] = second["workbench_calls"] = len(item["local_operations"]) + 1
    elif issue == "turns_over":
        first["workbench_calls"] = 1
    elif issue == "turns_under":
        second["workbench_calls"] = 0
    elif issue == "negative":
        first["workbench_calls"], second["workbench_calls"] = -1, 2
    else:
        meter["workbench_calls"] = True
    result = summarize(rows, {"feature": "split"})
    pair = result["pairs"][0]
    assert not pair["identified"] and pair["problems"][arm]
    assert result["minus_to_auto"]["overall"]["saving"] is None
    assert result["spent"] == result["known_spent"] == 300
    if arm == "minus":
        assert pair["native_comparable"]
        assert result["off_to_auto"]["overall"]["saving"] == pytest.approx(0.2)
    else:
        assert not pair["native_comparable"]
        assert result["off_to_auto"]["overall"]["saving"] is None


def test_one_compound_command_may_produce_more_than_one_local_receipt():
    from scripts.desktop_contrasts import summarize

    rows = fixture()
    for arm in ("auto", "minus"):
        first, second = rows[arm][0]["meter"]["turns"]
        first["workbench_calls"], second["workbench_calls"] = 0, 1
    result = summarize(rows, {"feature": "split"})
    assert result["pairs"][0]["identified"]
    assert result["pairs"][0]["withheld_calls"] == 2
    assert result["minus_to_auto"]["overall"]["saving"] == pytest.approx(1 / 3)
