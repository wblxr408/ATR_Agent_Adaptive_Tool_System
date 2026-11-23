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

from atr.capability_contract import validate
from atr.evolution_migration import MATRIX_ARMS, MATRIX_CONTROL, migration_gate
from atr.native_tools import COMPACT_WORKFLOW

MATRIX_FAMILIES = {"single": "single", "workflow": "multi", "low_frequency": "near"}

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


def measure(
    executable: str, model: str | None, family: str, treatment: bool, root: Path, *,
    compact: bool = False, matrix: bool = False, timeout: float = 165,
) -> dict[str, Any]:
    case = CASES[family]
    arm = "compact" if compact else "atr" if treatment else "baseline"
    workspace = root / f"{family}-{arm}"
    workspace.mkdir()
    command = [executable, "exec", "--ignore-user-config", "--ephemeral", "--skip-git-repo-check",
               "--sandbox", "read-only", "-C", str(workspace), "--json", "--color", "never", "-"]
    if model:
        command[-1:-1] = ["-m", model]
    allowed = ([COMPACT_WORKFLOW] if compact and family == "multi"
               else case["tools"] if treatment else [])
    discovery = matrix and treatment and not compact and bool(allowed)
    if treatment:
        native_args = ["-X", "utf8", "-m", "atr.mcp_server", "--client", "codex",
                       "--home", str(workspace / "control")]
        command[-1:-1] = [
            "-c", "mcp_servers.atr.command=" + json.dumps(sys.executable),
            "-c", "mcp_servers.atr.args=" + json.dumps(native_args),
            "-c", "mcp_servers.atr.enabled_tools="
            + json.dumps(["atr_run", "atr_search"] if discovery else ["atr_run"]),
            "-c", 'mcp_servers.atr.tools.atr_run.approval_mode="approve"',
        ]
    instruction = ("Use atr_run once per required operation in this order: "
                   + ", ".join(allowed) + ". Use distinct stable business keys for parse and select."
                   + " " + " ".join(CALL_RULES[tool] for tool in allowed if tool in CALL_RULES)
                   if allowed else "Solve directly without tools.")
    if discovery:
        instruction = "First call atr_search once to confirm the tool contracts. " + instruction
    if compact and allowed:
        if family == "multi":
            instruction = (
                'Call atr_run once with tool_id="native.csv-json", version="v1", '
                'business_key="parse-and-select", and inputs {"text":the literal CSV with '
                'line breaks,"row":1,"key":"note"}. Decode receipt.payload.summary as JSON.'
            )
        else:
            instruction += ' Also pass version="v1" explicitly.'
    candidate_rule = " Interpret \\n as a line break." if family != "near" else ""
    task = (case["task"] + " CSV is an unrelated label." if matrix and family == "near"
            else case["task"])
    prompt = (task + candidate_rule + " " + instruction
              + ' Use no other tools and no file access. Return a JSON object with only the key "result".')
    start = time.perf_counter()
    try:
        result = subprocess.run(command, input=prompt, capture_output=True, encoding="utf-8",
                                timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        return {"passed": False, "error": "timeout", "usage": None, "misfires": None,
                "unexpected_tools": None, "duration_ms": round((time.perf_counter() - start) * 1000)}
    duration = round((time.perf_counter() - start) * 1000)
    events = [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]
    items = [event["item"] for event in events if event.get("type") == "item.completed"]
    actual_tools: list[str] = []
    calls: list[dict[str, Any]] = []
    unexpected = 0
    attempts = lookups = 0
    failures: list[str] = []
    answer = None
    for item in items:
        if item["type"] == "agent_message":
            answer = item.get("text")
        elif item["type"] == "mcp_tool_call" and item.get("server") == "atr" and item.get("tool") == "atr_run":
            attempts += 1
            returned = item.get("result") or {}
            output = returned.get("structured_content") or returned.get("structuredContent") or {}
            output = output.get("result", output)
            if output.get("status") == "succeeded" and output.get("run_id"):
                tool = item["arguments"]["tool_id"]
                actual_tools.append(tool)
                value = (json.loads(output["receipt"]["payload"]["summary"])
                         if tool == COMPACT_WORKFLOW else output.get("output", {}).get("value"))
                calls.append({"tool": tool, "run_id": output["run_id"],
                              "value": value})
            else:
                error = output.get("error") or output.get("error_code")
                failures.append(error if isinstance(error, str) else "tool_call_failed")
        elif (item["type"] == "mcp_tool_call" and item.get("server") == "atr"
              and item.get("tool") == "atr_search"):
            lookups += 1
            if not discovery or item.get("status") not in {"completed", "succeeded"}:
                unexpected += 1
        elif item["type"] in {"mcp_tool_call", "command_execution", "file_change", "web_search"}:
            unexpected += 1
    try:
        observed = json.loads(answer or "{}").get("result")
    except (TypeError, ValueError):
        observed = None
    expected = [case["expected"]]
    if family == "multi" and not compact:
        expected = [case["expected"]["rows"], case["expected"]["selected"]]
    exact_outputs = not allowed or [call["value"] for call in calls] == expected
    usage = next((event.get("usage") for event in reversed(events)
                  if event.get("type") == "turn.completed"), None)
    receipts = check_tool_receipts(workspace / "control", calls)
    return {"passed": result.returncode == 0 and observed == case["expected"]
            and actual_tools == allowed and exact_outputs and receipts and not failures
            and not unexpected and (not discovery or lookups == 1),
            "duration_ms": duration, "usage": usage, "calls": calls,
            "misfires": len(failures) + int(actual_tools != allowed), "unexpected_tools": unexpected,
            "tool_errors": failures, "atr_calls": attempts, "lookup_calls": lookups,
            "model_rounds": (usage or {}).get("model_requests"),
            "error": None if result.returncode == 0 else client_error(events)}


def codex_version(executable: str) -> str:
    result = subprocess.run([executable, "--version"], capture_output=True, text=True,
                            timeout=10, check=True)
    return result.stdout.strip().removeprefix("codex-cli ")


def collect_matrix(args: argparse.Namespace, output: Path) -> None:
    token = json.loads(args.matrix_request.read_text(encoding="utf-8"))
    request = validate(1, "request", token)["payload"]
    if request["scope_ref"] != "read-only":
        raise ValueError("the Codex matrix collector requires the read-only evidence scope")
    if request["client"] != "codex" or codex_version(args.codex) != request["client_version"]:
        raise ValueError("the frozen plan does not name this Codex client version")
    if args.model and args.model != request["model"]:
        raise ValueError("the explicit model differs from the frozen plan")
    output.mkdir(parents=True, exist_ok=False)
    controls = {field: request[field] for field in MATRIX_CONTROL}
    samples = []
    for index, family in enumerate(request["task_families"]):
        order = MATRIX_ARMS[index:] + MATRIX_ARMS[:index]
        samples.append({
            "cohort_id": family, "task_family": family,
            "input_ref": f"csv-pilot/{family}/v1", "cache_policy_ref": "fresh-codex-session",
            "execution_order": list(order), "arms": {},
        })
    report = {"matrix_request": token, "data_scope_ref": "local/codex-jsonl",
              "cohorts": samples, "termination": "running",
              "launch_limits": {"maximum": args.max_launches, "deadline_seconds": args.deadline_seconds}}

    def persist() -> None:
        temporary = output / "report.tmp"
        temporary.write_text(json.dumps(report, indent=2), encoding="utf-8")
        temporary.replace(output / "report.json")

    def collect() -> str:
        deadline = time.monotonic() + args.deadline_seconds
        launches = 0
        for sample in samples:
            for ordinal, arm in enumerate(sample["execution_order"], start=1):
                remaining = deadline - time.monotonic()
                if remaining <= 0 or launches >= args.max_launches:
                    return "deadline" if remaining <= 0 else "launch_limit"
                launches += 1
                family = sample["task_family"]
                try:
                    observed = measure(args.codex, request["model"], MATRIX_FAMILIES[family],
                                       arm != "direct", output, compact=arm == "compact_atr",
                                       matrix=True, timeout=min(165, remaining))
                except (OSError, ValueError):
                    observed = {"error": "invalid_client_run"}
                usage = observed.get("usage")
                counters = ("atr_calls", "lookup_calls", "model_rounds", "duration_ms")
                token_keys = ("input_tokens", "cached_input_tokens", "output_tokens")
                scored = (observed.get("error") is None and isinstance(usage, dict)
                          and all(type(usage.get(key)) is int for key in token_keys)
                          and all(type(observed.get(key)) is int for key in counters))
                sample["arms"][arm] = {
                    "control": {**controls, "input_ref": sample["input_ref"],
                                "cache_policy_ref": sample["cache_policy_ref"]},
                    "ordinal": ordinal, "status": "scored" if scored else "unscored",
                    "run_ref": f"codex/{family}/{arm}",
                    "business_pass": observed["passed"] if scored else None,
                    "observed_business_pass": observed.get("passed"),
                    "usage": usage, "latency_ms": observed.get("duration_ms"),
                    **{key: observed.get(key) for key in counters if key != "duration_ms"},
                    "billing": None, "error": observed.get("error"),
                }
                persist()
                if observed.get("error") == "model_not_found":
                    return "model_not_found"
        return "finished"

    persist()
    report["termination"] = collect()
    persist()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex", required=True, help="Path to the installed Codex executable")
    parser.add_argument("--model", help="Override the shared Codex default with a supported model identifier")
    parser.add_argument("--output", required=True, type=Path, help="Fresh directory for evidence and control stores")
    parser.add_argument("--matrix-request", type=Path, help="Host-owned frozen ATR-01 request")
    parser.add_argument("--max-launches", type=int)
    parser.add_argument("--deadline-seconds", type=int)
    args = parser.parse_args()
    output = args.output.resolve()
    if args.matrix_request:
        if not args.max_launches or args.max_launches < 1 or not args.deadline_seconds or args.deadline_seconds < 1:
            parser.error("a matrix needs a positive --max-launches and --deadline-seconds")
        collect_matrix(args, output)
        print(output / "report.json")
        return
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
