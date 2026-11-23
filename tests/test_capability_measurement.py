from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from atr.cli import main
from atr.native import NativeSession
from scripts import measure_codex_evolution

ARMS = ("compact_atr", "direct", "current_atr")


def matrix() -> dict[str, Any]:
    request = {
        "matrix_ref": "matrix-1", "client": "codex", "client_version": "test-1",
        "model": "same-model", "scope_ref": "read-only", "root_budget_ref": "budget-1",
        "task_families": ["single", "workflow", "low_frequency"],
        "sample_plan_ref": "frozen-samples", "policy_ref": "frozen-rates",
    }
    samples = []
    for index, family in enumerate(request["task_families"]):
        order = ARMS[index:] + ARMS[:index]
        sample = {
            "cohort_id": family, "task_family": family, "input_ref": f"case/{family}",
            "cache_policy_ref": "fresh-session", "execution_order": list(order),
        }
        comparable = {
            **{key: request[key] for key in (
                "client", "client_version", "model", "scope_ref", "root_budget_ref"
            )},
            "input_ref": sample["input_ref"], "cache_policy_ref": sample["cache_policy_ref"],
        }
        sample["arms"] = {
            arm: {
                "control": comparable.copy(), "ordinal": ordinal, "status": "scored",
                "run_ref": f"run/{family}/{arm}", "business_pass": True,
                "atr_calls": int(arm != "direct" and family != "low_frequency"),
                "lookup_calls": int(arm == "current_atr" and family != "low_frequency"),
                "model_rounds": 1, "latency_ms": 125,
                "usage": {
                    "input_tokens": 100 + ordinal, "cached_input_tokens": 5,
                    "cache_write_input_tokens": 1, "output_tokens": 10,
                },
                "billing": None,
            }
            for ordinal, arm in enumerate(order, start=1)
        }
        samples.append(sample)
    return {
        "matrix_request": {
            "plan_version": "1.0.0", "capability_id": "ATR-01",
            "kind": "request", "payload": request,
        },
        "data_scope_ref": "synthetic/local", "cohorts": samples, "pairs": {},
    }


def price(
    report: dict[str, Any], work: Path, capsys: pytest.CaptureFixture[str]
) -> dict[str, Any]:
    path = work / "comparison.json"
    path.write_text(json.dumps(report), encoding="utf-8")
    assert main([
        "price-migration", str(path), "--input-rate", "2", "--cached-rate", "1",
        "--output-rate", "3", "--write-rate", "2",
    ]) == 0
    return json.loads(capsys.readouterr().out)


def test_matrix_pairs_same_case_controls_and_records_real_call_counts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    report = price(matrix(), tmp_path, capsys)
    assert report.get("result", {}).get("capability_id") == "ATR-01"
    payload = report["result"]["payload"]
    assert payload["verdict"] == "measurable"
    assert len(payload["cohorts"]) == 3
    single = payload["cohorts"][0]
    assert single["execution_order"] == list(ARMS)
    assert single["arms"]["direct"]["atr_calls"] == 0
    assert single["arms"]["current_atr"]["lookup_calls"] == 1
    assert single["arms"]["compact_atr"]["cached_input_tokens"] == 5


def test_matrix_does_not_merge_missing_or_different_conditions_and_cost_bases(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data = matrix()
    del data["cohorts"][0]["arms"]["compact_atr"]
    data["cohorts"][1]["arms"]["direct"]["control"]["model"] = "other-model"
    data["cohorts"][2]["arms"]["direct"]["billing"] = {
        "amount_microusd": 300, "receipt_ref": "billed/001",
    }
    report = price(data, tmp_path, capsys)
    assert report.get("result", {}).get("payload", {}).get("verdict") == "incomparable"
    cohorts = report["result"]["payload"]["cohorts"]
    assert cohorts[0]["arms"]["compact_atr"]["status"] == "missing"
    assert cohorts[1]["arms"]["direct"]["status"] == "unscored"
    assert cohorts[2]["arms"]["direct"]["cost"]["basis"] == "actual"
    assert cohorts[2]["arms"]["compact_atr"]["cost"]["basis"] == "estimate"
    assert report["contrasts"]["single"]["current_atr"]["estimated_saving_microusd"] is None
    assert report["contrasts"]["workflow"]["compact_atr"]["estimated_saving_microusd"] is None


def test_near_case_is_scored_without_claiming_savings_from_zero_reuse(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data = matrix()
    data["cohorts"][2]["arms"]["compact_atr"]["usage"]["input_tokens"] = 20
    report = price(data, tmp_path, capsys)
    assert report.get("result", {}).get("payload", {}).get("verdict") == "measurable"
    near = report["result"]["payload"]["cohorts"][2]["arms"]["compact_atr"]
    assert near["business_pass"] is True
    assert near["atr_calls"] == 0
    assert report["contrasts"]["low_frequency"]["compact_atr"] == {
        "attributable_to_reuse": False, "estimated_saving_microusd": None,
        "confirmed_saving_microusd": None,
    }


def test_measurement_cli_collects_each_frozen_arm_and_bounds_launches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = tmp_path / "matrix.json"
    request.write_text(json.dumps(matrix()["matrix_request"]), encoding="utf-8")
    calls = []

    def measure(executable: str, model: str, family: str, treatment: bool, root: Path, **options):
        calls.append((executable, model, family, treatment, options["compact"]))
        return {
            "passed": True, "error": None, "duration_ms": 10, "atr_calls": int(treatment),
            "lookup_calls": int(treatment and not options["compact"]), "model_rounds": 1,
            "usage": {"input_tokens": 100, "cached_input_tokens": 2,
                      "cache_write_input_tokens": 0, "output_tokens": 8},
        }

    monkeypatch.setattr(measure_codex_evolution, "measure", measure)
    monkeypatch.setattr(measure_codex_evolution, "codex_version", lambda _: "test-1", raising=False)
    output = tmp_path / "out"
    monkeypatch.setattr(sys, "argv", [
        "measure_codex_evolution", "--codex", "isolated-codex-fixture",
        "--output", str(output), "--matrix-request", str(request),
        "--max-launches", "8", "--deadline-seconds", "60",
    ])
    try:
        measure_codex_evolution.main()
        status = 0
    except SystemExit as exc:
        status = exc.code
    assert status == 0
    assert len(calls) == 8
    report = json.loads((output / "report.json").read_text(encoding="utf-8"))
    assert report["cohorts"][0]["execution_order"] == ["direct", "current_atr", "compact_atr"]
    assert report["cohorts"][1]["execution_order"] == ["current_atr", "compact_atr", "direct"]
    assert calls[:3] == [
        ("isolated-codex-fixture", "same-model", "single", False, False),
        ("isolated-codex-fixture", "same-model", "single", True, False),
        ("isolated-codex-fixture", "same-model", "single", True, True),
    ]
    assert len(report["cohorts"][2]["arms"]) == 2
    assert report["termination"] == "launch_limit"


def test_compact_measurement_scores_native_receipt_from_client_events(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def transport(command, **options):
        work = Path(command[command.index("-C") + 1])
        inputs = {"text": 'note,id\n"comma,value",001\n,002\n',
                  "row": 1, "key": "note"}
        with NativeSession(work / "control") as native:
            outcome = native.run("native.csv-json", inputs, "frozen-probe", version="v1")
        assert outcome["status"] == "succeeded"
        final = json.loads(outcome["receipt"]["payload"]["summary"])
        assert "version=\"v1\"" in options["input"]
        events = [
            {"type": "item.completed", "item": {
                "type": "mcp_tool_call", "server": "atr", "tool": "atr_run",
                "arguments": {"tool_id": "native.csv-json"},
                "result": {"structured_content": outcome},
            }},
            {"type": "item.completed", "item": {
                "type": "agent_message", "text": json.dumps({"result": final}),
            }},
            {"type": "turn.completed", "usage": {
                "input_tokens": 700, "cached_input_tokens": 75, "output_tokens": 20,
                "cache_write_input_tokens": 0, "model_requests": 2,
            }},
        ]
        return subprocess.CompletedProcess(
            command, 0, "\n".join(json.dumps(event) for event in events), "",
        )

    monkeypatch.setattr(measure_codex_evolution.subprocess, "run", transport)
    result = measure_codex_evolution.measure(
        "local-transport", "fixture", "multi", True, tmp_path, compact=True, matrix=True,
    )
    assert result["passed"] is True
    assert result["atr_calls"] == 1 and result["lookup_calls"] == 0
    assert result["calls"][0]["version"] == "v1" and result["model_rounds"] == 2
