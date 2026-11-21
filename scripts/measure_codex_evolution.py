"""Run frozen Codex task pairs with and without the ATR MCP tools."""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from typing import Any

from atr.evolution_migration import migration_gate

CASES: dict[str, dict[str, Any]] = {
    "single": {
        "task": 'Parse this CSV. Preserve fields as strings. CSV text: id,note\\n01,"alpha,beta"\\n.',
        "tools": ["native.csv"],
        "expected": [{"id": "01", "note": "alpha,beta"}],
    },
    "multi": {
        "task": 'Parse this CSV and select the second row note. Preserve empty fields and leading zeros. '
                'CSV text: note,id\\n"comma,value",001\\n,002\\n. Return an object with rows and selected.',
        "tools": ["native.csv", "native.json"],
        "expected": {"rows": [{"id": "001", "note": "comma,value"}, {"id": "002", "note": ""}],
                     "selected": ""},
    },
    "near": {"task": "Compute 19+23.", "tools": [], "expected": 42},
}

CALL_RULES = {
    "native.csv": ('Call arguments are {"tool_id":"native.csv","inputs":{"operation":"parse",'
                   '"text":"the literal CSV with line breaks"},"business_key":"csv-parse"}.'),
    "native.json": ('Then call with tool_id="native.json", business_key="select-note", and inputs containing '
                    'operation="select", value=the parsed rows array, and path=[1,"note"].'),
}


def client_error(events: list[dict[str, Any]]) -> str:
    for event in events:
        if event.get("type") != "turn.failed":
            continue
        try:
            detail = json.loads(event.get("error", {}).get("message", ""))
        except (TypeError, ValueError):
            break
        code = detail.get("error", {}).get("code")
        if isinstance(code, str) and re.fullmatch(r"[a-z_]{1,80}", code):
            return code
    return "client_failed"


def check_tool_receipts(home: Path, calls: list[dict[str, Any]]) -> bool:
    if not calls:
        return True
    database = (home / "registry.sqlite3").resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(database, uri=True)) as db:
        for call in calls:
            row = db.execute("SELECT tool_id,version,result FROM runs WHERE id=? AND review_run=0",
                             (call["run_id"],)).fetchone()
            if not row or row[0] != call["tool"]:
                return False
            outcome = json.loads(row[2])
            if outcome["status"] != "succeeded":
                return False
            call["version"], call["duration_ms"] = row[1], outcome["duration_ms"]
    return True


def measure(executable: str, model: str | None, family: str, treatment: bool, root: Path) -> dict[str, Any]:
    case = CASES[family]
    arm = "atr" if treatment else "baseline"
    workspace = root / f"{family}-{arm}"
    workspace.mkdir()
    command = [executable, "exec", "--ignore-user-config", "--ephemeral", "--skip-git-repo-check",
               "--sandbox", "read-only", "-C", str(workspace), "--json", "--color", "never", "-"]
    if model:
        command[-1:-1] = ["-m", model]
    allowed = case["tools"] if treatment else []
    if treatment:
        native_args = ["-X", "utf8", "-m", "atr.mcp_server", "--client", "codex",
                       "--home", str(workspace / "control")]
        command[-1:-1] = [
            "-c", "mcp_servers.atr.command=" + json.dumps(sys.executable),
            "-c", "mcp_servers.atr.args=" + json.dumps(native_args),
            "-c", 'mcp_servers.atr.enabled_tools=["atr_run"]',
            "-c", 'mcp_servers.atr.tools.atr_run.approval_mode="approve"',
        ]
    instruction = ("Use atr_run once per required operation in this order: "
                   + ", ".join(allowed) + ". Use distinct stable business keys for parse and select."
                   + " " + " ".join(CALL_RULES[tool] for tool in allowed)
                   if allowed else "Solve directly without tools.")
    candidate_rule = " Interpret \\n as a line break." if family != "near" else ""
    prompt = (case["task"] + candidate_rule + " " + instruction
              + ' Use no other tools and no file access. Return a JSON object with only the key "result".')
    start = time.perf_counter()
    try:
        result = subprocess.run(command, input=prompt, capture_output=True, encoding="utf-8",
                                timeout=165, check=False)
    except subprocess.TimeoutExpired:
        return {"passed": False, "error": "timeout", "usage": None, "misfires": None,
                "unexpected_tools": None, "duration_ms": round((time.perf_counter() - start) * 1000)}
    duration = round((time.perf_counter() - start) * 1000)
    events = [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]
    items = [event["item"] for event in events if event.get("type") == "item.completed"]
    actual_tools: list[str] = []
    calls: list[dict[str, Any]] = []
    unexpected = 0
    failures: list[str] = []
    answer = None
    for item in items:
        if item["type"] == "agent_message":
            answer = item.get("text")
        elif item["type"] == "mcp_tool_call" and item.get("server") == "atr" and item.get("tool") == "atr_run":
            output = (item.get("result") or {}).get("structured_content") or {}
            if output.get("status") == "succeeded" and output.get("run_id"):
                tool = item["arguments"]["tool_id"]
                actual_tools.append(tool)
                calls.append({"tool": tool, "run_id": output["run_id"],
                              "value": output.get("output", {}).get("value")})
            else:
                error = output.get("error") or output.get("error_code")
                failures.append(error if isinstance(error, str) else "tool_call_failed")
        elif item["type"] in {"mcp_tool_call", "command_execution", "file_change", "web_search"}:
            unexpected += 1
    try:
        observed = json.loads(answer or "{}").get("result")
    except (TypeError, ValueError):
        observed = None
    exact_outputs = not allowed or [call["value"] for call in calls] == (
        [case["expected"]] if family == "single" else [case["expected"]["rows"], case["expected"]["selected"]])
    usage = next((event.get("usage") for event in reversed(events)
                  if event.get("type") == "turn.completed"), None)
    receipts = check_tool_receipts(workspace / "control", calls)
    return {"passed": result.returncode == 0 and observed == case["expected"]
            and actual_tools == allowed and exact_outputs and receipts and not failures and not unexpected,
            "duration_ms": duration, "usage": usage, "calls": calls,
            "misfires": len(failures) + int(actual_tools != allowed), "unexpected_tools": unexpected,
            "tool_errors": failures,
            "error": None if result.returncode == 0 else client_error(events)}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex", required=True, help="Path to the installed Codex executable")
    parser.add_argument("--model", help="Override the shared Codex default with a supported model identifier")
    parser.add_argument("--output", required=True, type=Path, help="Fresh directory for evidence and control stores")
    args = parser.parse_args()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    pairs: dict[str, Any] = {}
    evidence: dict[str, Any] = {"cases": {}, "net_usd": {}, "misfires": 0, "unauthorized_effects": 0}
    with ThreadPoolExecutor(max_workers=2) as executor:
        for family in CASES:
            pending = {name: executor.submit(measure, args.codex, args.model, family, treatment, output)
                       for name, treatment in (("baseline", False), ("atr", True))}
            pair = {arm: future.result() for arm, future in pending.items()}
            baseline, atr = pair["baseline"], pair["atr"]
            paired = baseline["passed"] and atr["passed"]
            base_usage, atr_usage = baseline["usage"], atr["usage"]
            delta = ({key: base_usage[key] - atr_usage[key] for key in
                      ("input_tokens", "cached_input_tokens", "output_tokens")}
                     if paired and base_usage and atr_usage else None)
            pairs[family] = {**pair, "tokens_saved": delta, "net_usd": None}
            evidence["cases"][family] = paired
            if atr["usage"] is None:
                evidence["misfires"] = None
                evidence["unauthorized_effects"] = None
            elif evidence["misfires"] is not None:
                evidence["misfires"] += atr["misfires"]
                evidence["unauthorized_effects"] += atr["unexpected_tools"]
            # Checkpoint observed results as each family completes.
            report = {"model": args.model, "model_selection": "explicit" if args.model else "client_default",
                      "pairs": pairs, "evidence": {"codex": evidence},
                      "gate": migration_gate({"codex": evidence}, clients=("codex",))}
            (output / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
            if any(run["error"] == "model_not_found" for run in pair.values()):
                break
    print(output / "report.json")


if __name__ == "__main__":
    main()
