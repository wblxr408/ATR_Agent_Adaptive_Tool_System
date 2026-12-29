"""Only costs at or after the verified intervention can support a terminal decision."""

from copy import deepcopy
from pathlib import Path

import pytest
import test_marginal

from atr import adaptive, marginal
from scripts.desktop_contrasts import summarize

project = test_marginal.project
batch = test_marginal.batch


def _place(rows):
    # Preserve every cumulative counter. First-turn work is already paid.
    for arm, second in [("auto", 50), ("minus", 30)]:
        row = rows[arm][0]
        costs = row["meter"]["noncached"] - second, second
        for i, (op, turn, cost) in enumerate(
            zip(row["local_operations"], row["meter"]["turns"], costs, strict=True), 1
        ):
            op["turn"] = i
            turn["usage"]["input_tokens"] += cost - turn["noncached"]
            turn["noncached"] = cost
            turn["workbench_calls"] = 1
            # The candidate's second-turn parent alone is cheaper than the
            # withheld alternative. Its children reverse that apparent saving.
            turn["agent_noncached"] = 27 if i == 2 and arm == "auto" else 0
        row["meter"]["agent_noncached"] = sum(t["agent_noncached"] for t in row["meter"]["turns"])
        row["meter"]["turns"][1]["first_request_cached"] = 30 if arm == "auto" else 20


def test_second_turn_can_lose_even_when_full_delivery_saves_tokens(batch):
    for trial in (1, 2):
        home, rows, manifest, _ = batch(trial)
        _place(rows)
        contrasts = summarize(rows, {"feature": test_marginal.OP})
        assert contrasts["minus_to_auto"]["overall"]["saving"] > 0
        (event,) = marginal.record(home, rows, manifest, contrasts)
        assert event["delta"] == 70 and event["cold_delta"] == 30
        assert event["vote"] == "direct"
        assert event["from_turn"] == 2
        assert event["window_delta"] == -20 and event["window_cold_delta"] == -30
        assert event["advice"] == ("observe" if trial == 1 else "direct")


def test_first_turn_cache_alone_can_reverse_total_direction(batch):
    home, rows, manifest, _ = batch(minus=100)
    _place(rows)
    # Both first turns cost 90 without cache. Hits of 60 versus 20 make the
    # full arm appear cheaper overall despite costing 20 more after intervention.
    contrasts = summarize(rows, {"feature": test_marginal.OP})
    (event,) = marginal.record(home, rows, manifest, contrasts)
    assert event["delta"] == 20 and event["cold_delta"] == -20
    assert event["window_delta"] == -20 and event["window_cold_delta"] == -30
    assert event["from_turn"] == 2 and event["vote"] == "direct"


@pytest.mark.parametrize(
    "problem", ["wrong_turn", "unknown_turn", "prefix_failed", "cache_flip", "missing_bill"]
)
def test_ambiguous_window_cannot_support_a_preference(batch, problem):
    home, rows, manifest, _ = batch()
    _place(rows)
    cut = rows["minus"][0]
    if problem == "wrong_turn":
        cut["local_operations"][1]["turn"] = 1
        first, second = cut["meter"]["turns"]
        first["workbench_calls"], second["workbench_calls"] = 2, 0
    elif problem == "unknown_turn":
        del cut["local_operations"][1]["turn"]
    elif problem == "prefix_failed":
        cut["by_turn"][0].update(passed=False, correct=0)
        cut["checks"]["1.delivery"] = False
    elif problem == "cache_flip":
        # Second-turn net difference -20 becomes +5 with the first request cold.
        rows["auto"][0]["meter"]["turns"][1]["first_request_cached"] = 5
        rows["auto"][0]["meter"]["turns"][1]["first_request_input"] = 15
        cut["meter"]["turns"][1]["first_request_cached"] = 30
    else:
        cut["meter"]["turns"][0]["last_usage_checks"] -= 1
    contrasts = summarize(rows, {"feature": test_marginal.OP})
    events = marginal.record(home, rows, manifest, contrasts)
    assert all(e["vote"] == e["advice"] == "observe" for e in events)


def test_target_window_counts_later_turns_without_charging_their_cache_hits(batch):
    home, rows, manifest, _ = batch(reviewed=False)
    _place(rows)
    for arm, amount in [("off", 15), ("auto", 10), ("minus", 50)]:
        row = rows[arm][0]
        meter = row["meter"]
        first, second = meter["turns"]
        first["noncached"] -= amount
        first["usage"]["input_tokens"] -= amount
        # Add a later turn by moving part of the first turn's input charge.
        # This preserves the original total and the first request's cache hit.
        third = deepcopy(second)
        third.update(
            turn=3,
            workbench_calls=0,
            agent_noncached=0,
            noncached=amount,
            first_request_cached=0,
            first_request_input=amount,
        )
        later_hits = 10 if arm == "minus" else 0
        second["usage"]["input_tokens"] -= later_hits
        second["usage"]["cached_input_tokens"] -= later_hits
        second["first_request_input"] -= later_hits
        third["first_request_cached"] = later_hits
        third["first_request_input"] += later_hits
        third["usage"].update(
            input_tokens=amount + later_hits, cached_input_tokens=later_hits, output_tokens=0
        )
        meter["turns"].append(third)
        meter["receipts"] += 2
        meter["last_usage_checks"] += 2
        row["checks"]["3.delivery"] = True
        row["by_turn"].append(dict(passed=True, correct=1, possible=1))
    contrasts = summarize(rows, {"feature": test_marginal.OP})
    assert (
        adaptive.review_study(home, Path.cwd(), rows["off"], rows["auto"], manifest[:2])["reviewed"]
        == 1
    )
    (event,) = marginal.record(home, rows, manifest, contrasts)
    assert event["vote"] == "prefer"
    # Turn 2 was a loss. Turn 3 saved 40. Only turn 2's first request is adjusted.
    assert event["from_turn"] == 2
    assert event["window_delta"] == 20 and event["window_cold_delta"] == 10
