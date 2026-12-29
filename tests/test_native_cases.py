"""Validate independent scoring and content from the frozen repository snapshot."""

from __future__ import annotations

import csv
import io
import json
import math
import statistics
import subprocess
from pathlib import Path
from typing import Any

import pytest

from scripts.native_cases import cases


def challenge(name: str) -> dict[str, Any]:
    suite = {case["name"]: case for case in cases()}
    assert set(suite) >= {"gate", "receipt", "latency", "paired"}
    return suite[name]


def data(item: dict[str, Any]) -> list[dict[str, str]]:
    (raw,) = item["files"].values()
    return list(csv.DictReader(io.StringIO(raw.decode("utf8"))))


def test_gate_audit_graded_per_decision() -> None:
    # Decisions were independently traced on the original hook with an active registry.
    check = challenge("gate")["check"]
    reply = {
        "definition": 66,
        "caller": 29,
        "veto": 32,
        "shortcut": 18,
        "compound": ["ALLOW", False],
        "conversion": ["DIRECT", True],
        "eleven": ["DIRECT", False],
        "twelve": ["ALLOW", True],
        "after_change": [False, True, False, True],
    }
    scores = check(reply)
    assert len(scores) >= 8 and all(scores.values())
    reply["compound"] = ["ALLOW", True]
    reply["conversion"] = ["DIRECT", 1]
    assert {k for k, v in check(reply).items() if not v} == {"compound", "conversion"}


def test_receipt_contract_and_budget_regression() -> None:
    # Independently checked against the consumer's projected result, including bytes.
    check = challenge("receipt")["check"]
    reply = {
        "definition": 30,
        "caller": 47,
        "wrapper": 17,
        "max_budget": 16384,
        "default_budget": 960,
        "empty_fields": {"selected": 42},
        "absent_field": {},
        "tiny": {"truncated": True},
        "tiny_size": len(json.dumps({"truncated": True}).encode()),
        "fallback": 108,
        "strict": False,
    }
    assert len(check(reply)) >= 9 and all(check(reply).values())
    reply.update(strict=True, tiny_size=1, tiny={"truncated": 1})
    assert {k for k, v in check(reply).items() if not v} == {"strict", "tiny_size", "tiny"}
    del reply["absent_field"]
    assert not check(reply)["absent_field"]


@pytest.mark.parametrize("name", ["gate", "receipt", "latency", "paired"])
@pytest.mark.parametrize("broken", [{}, None, [], True, {"leaked": 1}])
def test_no_credit_for_missing_or_invalid_answers(name: str, broken: Any) -> None:
    score = challenge(name)["check"](broken)
    assert score and not any(score.values())


def test_latency_against_original_usage_records() -> None:
    item = challenge("latency")
    source = json.loads(
        subprocess.check_output(
            ["git", "show", "ebfdc21:docs/desk-evidence.json"],
            cwd=Path(__file__).resolve().parents[1],
        )
    )
    expected = {(r["case"], r["arm"]): r["elapsed_ms"] for r in source}
    actual = data(item)
    assert len(actual) == len(expected) == 36
    assert {(r["case"], r["arm"]): int(r["elapsed_ms"]) for r in actual} == expected
    reply: dict[str, Any] = {}
    for group in ("native", "auto", "present"):
        times = [v for (_, arm), v in expected.items() if arm == group]
        avg = statistics.mean(times)
        dev = statistics.stdev(times)
        reply[group] = [
            len(times),
            round(avg, 2),
            round(dev, 2),
            round(statistics.median(times), 2),
        ]
    reply["fastest"] = min(reply, key=lambda k: reply[k][1])
    reply["reduction_pct"] = round(100 * (1 - reply["present"][1] / reply["native"][1]), 2)
    check = item["check"]
    assert len(check(reply)) >= 8 and all(check(reply).values())
    reply["native"][2] = round(
        statistics.pstdev([v for (_, arm), v in expected.items() if arm == "native"]), 2
    )
    assert sum(not v for v in check(reply).values()) == 1
    reply["auto"] = []
    assert sum(not v for v in check(reply).values()) == 5


def test_pair_by_identifier_not_row_position() -> None:
    item = challenge("paired")
    observations = data(item)
    source = json.loads(
        subprocess.check_output(
            ["git", "show", "ebfdc21:docs/desk-evidence.json"],
            cwd=Path(__file__).resolve().parents[1],
        )
    )
    expected = {
        (r["case"], r["arm"]): r["usage"]["input_tokens"]
        - r["usage"]["cached_input_tokens"]
        + r["usage"]["output_tokens"]
        for r in source
        if r["arm"] in {"native", "present"}
    }
    assert len(observations) == len(expected) == 24
    assert {(r["case"], r["arm"]): int(r["tokens"]) for r in observations} == expected
    diffs = {
        name: expected[name, "present"] - value
        for (name, arm), value in expected.items()
        if arm == "native"
    }
    changes = list(diffs.values())
    avg = statistics.mean(changes)
    sd = statistics.stdev(changes)
    half = 2.20098516 * sd / math.sqrt(len(changes))
    reply = {
        "n": len(changes),
        "mean": round(avg, 2),
        "sd": round(sd, 2),
        "median": statistics.median(changes),
        "lower": round(avg - half, 2),
        "upper": round(avg + half, 2),
        "fewer": sum(x < 0 for x in changes),
        "higher": sum(x > 0 for x in changes),
        "largest": max(diffs, key=lambda k: diffs[k]),
        "supports_lower_mean": avg + half < 0,
    }
    check = item["check"]
    assert len(check(reply)) >= 8 and all(check(reply).values())
    reply.update(mean=-avg, sd=float("nan"), upper=float("inf"), supports_lower_mean=True)
    assert {k for k, v in check(reply).items() if not v} == {
        "mean",
        "sd",
        "upper",
        "supports_lower_mean",
    }


def held(name: str) -> dict[str, Any]:
    from scripts.native_cases import holdout

    suite = {item["name"]: item for item in holdout()}
    assert set(suite) == {"billing", "review", "failure_cost", "replication"}
    assert {f for task in cases() for f in task["files"]}.isdisjoint(
        f for task in suite.values() for f in task["files"]
    )
    return suite[name]


def test_billing_regression_audit() -> None:
    score = held("billing")["check"]
    reply = dict(
        definition=14,
        test=9,
        formula=67,
        reject_loss=77,
        verdicts=["incomplete", "hold", "sample_improved", "incomplete"],
        lost=["1"],
        cost=60,
        new_cost=30,
        failed_assertions=[44, 50],
        duplicate="2/auto:duplicate",
    )
    assert all(score(reply).values()) and len(score(reply)) >= 8
    reply.update(failed_assertions=[44], cost=40)
    assert {k for k, v in score(reply).items() if not v} == {"failed_assertions", "cost"}


def test_learning_review_lifecycle() -> None:
    score = held("review")["check"]
    reply = dict(
        observe=44,
        review=100,
        minimum=2,
        source_count=1,
        sequence=[False, False, True],
        statuses=["hold", "rejected", "hold"],
        audited=[False, True, False],
        resolved=False,
        value=3,
    )
    assert all(score(reply).values()) and len(score(reply)) >= 8
    reply.update(sequence=[False, True, True], resolved=0, audited=[False, True, True])
    assert {k for k, v in score(reply).items() if not v} == {"sequence", "resolved", "audited"}


def trials() -> list[dict[str, Any]]:
    return json.loads(
        subprocess.check_output(
            ["git", "show", "ebfdc21:docs/desk-trials.json"],
            cwd=Path(__file__).resolve().parents[1],
        )
    )


def test_failure_cost_denominator_includes_failures() -> None:
    item = held("failure_cost")
    observed = data(item)
    source = [row for row in trials() if row["round"] in {"surfaces", "mcp-r2", "mcp-r3"}]
    assert len(observed) == len(source) == 12
    reply: dict[str, Any] = {}
    for group in ("legacy", "mcp", "forced"):
        rows = [row for row in observed if row["arm"] == group]
        tokens = sum(int(row["tokens"]) for row in rows)
        count = sum(int(row["ok"]) for row in rows)
        expected = [r for r in source if r["arm"] == group]
        assert tokens == sum(
            r["usage"]["input_tokens"]
            + r["usage"]["output_tokens"]
            - r["usage"]["cached_input_tokens"]
            for r in expected
        )
        assert count == sum(r["passed"] for r in expected)
        reply[group] = [len(rows), count, tokens, round(tokens / count, 2)]
    reply["cheapest"] = min(reply, key=lambda k: reply[k][-1])
    reply["ratio"] = round(reply["forced"][-1] / reply["legacy"][-1], 2)
    score = item["check"]
    assert len(score(reply)) >= 9 and all(score(reply).values())
    reply["forced"][-1] = round(reply["forced"][2] / reply["forced"][0], 2)
    assert sum(not v for v in score(reply).values()) == 1


def test_replication_paired_interval_and_change() -> None:
    item = held("replication")
    observed = data(item)
    costs = {(row["case"], row["arm"]): int(row["tokens"]) for row in observed}
    raw = {
        (r["case"], r["arm"]): r["usage"]["input_tokens"]
        - r["usage"]["cached_input_tokens"]
        + r["usage"]["output_tokens"]
        for r in trials()
        if (r["round"], r["arm"]) in {("native", "native"), ("release", "present")}
    }
    assert costs == raw and len(observed) == 12
    paired = {
        case: costs[case, "present"] - value
        for (case, arm), value in costs.items()
        if arm == "native"
    }
    changes = list(paired.values())
    sd = statistics.stdev(changes)
    avg = statistics.mean(changes)
    se = sd / math.sqrt(len(changes))
    bound = 2.57058184 * se
    reply = {
        "n": len(changes),
        "mean": round(avg, 2),
        "sd": round(sd, 2),
        "se": round(se, 2),
        "t": round(avg / se, 2),
        "lower": round(avg - bound, 2),
        "upper": round(avg + bound, 2),
        "all_lower": max(changes) < 0,
        "significant": abs(avg) > bound,
        "without_short": round(statistics.mean(v for k, v in paired.items() if k != "short"), 2),
    }
    score = item["check"]
    assert all(score(reply).values()) and len(score(reply)) >= 8
    reply.update(significant=reply["all_lower"], without_short=reply["mean"])
    assert {k for k, v in score(reply).items() if not v} == {"significant", "without_short"}
