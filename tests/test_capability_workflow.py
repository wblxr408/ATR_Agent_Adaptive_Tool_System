from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from atr.models import ExecutionResult
from atr.native import NativeSession
from atr.native_tools import builtins

TOOL = "native.csv-json"


def test_csv_workflow_returns_only_final_value_and_one_root_operation(tmp_path: Path) -> None:
    with NativeSession(tmp_path / "control") as session:
        csv = 'note,id\n"quoted, value",001\n,002\n'
        result = session.run(TOOL, {"text": csv, "row": 1, "key": "note"}, "compact-01")
        assert result["status"] == "succeeded", result
        receipt = result["receipt"]["payload"]
        assert json.loads(receipt["summary"]) == {
            "rows": [{"note": "quoted, value", "id": "001"}, {"note": "", "id": "002"}],
            "selected": "",
        }
        roots = session.runtime.store.rows(
            "SELECT tool_id FROM runs WHERE review_run=0 AND parent IS NULL"
        )
        assert [r["tool_id"] for r in roots] == [TOOL]
        rows = session.run("native.csv", {"operation": "parse", "text": csv}, "split-parse")
        selected = session.run("native.json", {
            "operation": "select", "value": rows["output"]["value"], "path": [1, "note"],
        }, "split-select")
        assert json.loads(receipt["summary"]) == {
            "rows": rows["output"]["value"], "selected": selected["output"]["value"],
        }


def test_workflow_failure_leaves_no_final_artifact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with NativeSession(tmp_path / "control") as session:
        result = session.run(
            TOOL, {"text": "id\n001\n", "row": 9, "key": "id"}, "compact-failure"
        )
        assert result.get("run_id"), result
        assert result["status"] == "failed"
        assert result["receipt"]["payload"]["effect_status"] == "none"
        assert result["receipt"]["payload"]["artifact_ref"] is None
        assert not session.runtime.store.rows(
            "SELECT ref FROM artifacts WHERE run_id=? AND name='compact-output'",
            (result["run_id"],),
        )
        monkeypatch.setattr(session.runtime, "execute", lambda *_, **__: ExecutionResult(
            run_id="run_unresolved", mode="tool", tool_id=TOOL,
            status="failed", error_code="interrupted_unknown_effects",
        ))
        interrupted = session.run(
            TOOL, {"text": "id\n001\n", "row": 0, "key": "id"}, "interrupted",
        )
        assert interrupted["receipt"]["payload"]["status"] == "unknown_effect"
        assert interrupted["receipt"]["payload"]["effect_status"] == "unknown"
        assert interrupted["receipt"]["payload"]["artifact_ref"] is None


def test_large_workflow_output_is_bounded_and_owned_by_task(tmp_path: Path) -> None:
    home = tmp_path / "control"
    with NativeSession(home) as session:
        run = session.run(
            TOOL, {"text": "id\n" + "中文" * 120 + "\n", "row": 0, "key": "id"},
            "compact-large", receipt_budget_bytes=80,
        )
        assert run["status"] == "succeeded", run
        receipt = run["receipt"]["payload"]
        assert receipt["summary_bytes"] == len(receipt["summary"].encode("utf-8")) <= 80
        assert "中文" not in receipt["summary"]
        ref = receipt["artifact_ref"]
        page = session.read_workflow_output(ref)
        assert page["status"] == "succeeded"
        assert json.loads(page["text"])["selected"] == "中文" * 120
        parts = []
        offset = 0
        while True:
            page = session.read_workflow_output(ref, offset=offset, limit=73)
            assert page["status"] == "succeeded"
            assert page["next_offset"] > offset
            parts.append(page["text"])
            offset = page["next_offset"]
            if not page["truncated"]:
                break
        assert json.loads("".join(parts))["selected"] == "中文" * 120
        with NativeSession(home) as another:
            assert another.read_workflow_output(ref)["error"] == "permission_denied"


def test_csv_workflow_is_available_through_existing_stdio_mcp_tool(tmp_path: Path) -> None:
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"protocolVersion": "2025-11-25", "capabilities": {},
                    "clientInfo": {"name": "atr-contract", "version": "1"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
         "params": {"name": "atr_run", "arguments": {
             "tool_id": TOOL, "version": "v1", "business_key": "mcp-csv-json",
             "inputs": {"text": 'id,note\n01,"甲,乙"\n02,\n', "row": 1, "key": "note"},
         }}},
    ]
    process = subprocess.Popen(
        [sys.executable, "-m", "atr.mcp_server", "--home", str(tmp_path / "control")],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8",
    )
    try:
        assert process.stdin and process.stdout
        for request in requests:
            process.stdin.write(json.dumps(request) + "\n")
            process.stdin.flush()
            if "id" not in request:
                continue
            for line in process.stdout:
                response = json.loads(line)
                if response.get("id") == request["id"]:
                    break
            else:
                raise AssertionError("MCP did not return the requested response")
        result = response["result"]["structuredContent"]
        outcome = result.get("result", result)
        assert outcome["status"] == "succeeded", outcome
        final = json.loads(outcome["receipt"]["payload"]["summary"])
        assert final["rows"][0] == {"id": "01", "note": "甲,乙"}
        assert final["selected"] == ""
    finally:
        if process.stdin:
            process.stdin.close()
        try:
            process.wait(timeout=12)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def test_compact_workflow_and_existing_operator_bundles_share_first_admission(
    tmp_path: Path,
) -> None:
    home = tmp_path / "control"
    home.mkdir()
    original, cases, rule = builtins()[0]
    custom = []
    for number in range(5):
        program = original.model_copy(deep=True)
        program.manifest.id = f"local.operator{number}"
        program.files["main.py"] += f"\n# unique operator bundle {number}\n"
        custom.append({
            "program": program.model_dump(mode="json"),
            "cases": [case.model_dump(mode="json") for case in cases],
            "call_rule": rule.model_dump(mode="json"),
        })
    (home / "native-tools.json").write_text(json.dumps(custom), encoding="utf-8")
    with NativeSession(home) as session:
        data = session.run("local.operator4", {"operation": "select", "value": 42}, "custom")
        compact = session.run(TOOL, {"text": "a\n01\n", "row": 0, "key": "a"}, "compact")
        assert data["output"]["value"] == 42
        assert json.loads(compact["receipt"]["payload"]["summary"])["selected"] == "01"
