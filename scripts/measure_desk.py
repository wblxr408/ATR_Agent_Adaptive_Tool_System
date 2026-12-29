"""Run same-input native Codex vs ATR. No app or global hook configuration is edited."""

from __future__ import annotations

import argparse
import csv
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from atr.outcomes import summarize

ROOT = Path(__file__).resolve().parents[1]
REV = "e393844"
Record = dict[str, Any]


def tasks() -> list[Record]:
    def git(*args: str) -> bytes:
        return subprocess.check_output(["git", *args], cwd=ROOT)

    inv = []
    sums: dict[str, int] = {}
    for item in git("ls-tree", "-rl", REV, "atr", "tests", "scripts").decode().splitlines():
        head, file = item.split("\t", 1)
        if not file.endswith(".py"):
            continue
        amt = int(head.split()[-1])
        area = file.split("/")[0]
        inv.append(f"{file},{area},{amt}")
        sums[area] = sums.get(area, 0) + amt
    inventory = "file,area,bytes\n" + "\n".join(inv) + "\n"

    def case(name: str, question: str, files: dict[str, bytes], expected: Any) -> Record:
        return dict(case=name, question=question, files=files, expected=expected)

    data = {"inventory.csv": inventory.encode()}
    patch = git("diff", "--no-ext-diff", "931f6d5", REV, "--", "atr/native.py")
    largest = {
        area: max(int(s.rsplit(",", 1)[1]) for s in inv if s.split(",")[1] == area) for area in sums
    }
    leaders = dict(sorted(sums.items(), key=lambda kv: kv[1], reverse=True)[:2])
    # Independent reference computed over Git blob lengths, never by the ATR engine.
    grouped: dict[str, list[int]] = {}
    for row in csv.DictReader(inventory.splitlines()):
        grouped.setdefault(row["area"], []).append(int(row["bytes"]))
    filtered = {
        key: sum(n for n in nums if n > 10000)
        for key, nums in grouped.items()
        if any(n > 10000 for n in nums)
    }
    large = {
        key: sum(n >= 10000 for n in nums)
        for key, nums in grouped.items()
        if any(n >= 10000 for n in nums)
    }
    small = {
        key: max(n for n in nums if n < 5000)
        for key, nums in grouped.items()
        if any(n < 5000 for n in nums)
    }
    return [
        case("short", "计算 19+23。", {}, 42),
        case("aggregate", "将 inventory.csv 按 area 分组汇总 bytes。", data, sums),
        case(
            "cell",
            "从 inventory.csv 提取第 37 个数据行的 file 列，第一条数据算第 1 行。",
            data,
            inv[36].split(",")[0],
        ),
        case("count", "统计 inventory.csv 的数据行数，不含表头。", data, len(inv)),
        case(
            "definition",
            "定位函数 evaluate_roi 的定义，给出起始行号。",
            {"roi_gate.py": git("show", REV + ":atr/roi_gate.py")},
            66,
        ),
        case(
            "receipts",
            "定位函数 build_compact_receipt 的定义，给出起始行号。",
            {"receipts.py": git("show", REV + ":atr/receipts.py")},
            30,
        ),
        case(
            "patch",
            "分析 change.patch 中的代码差异，统计新增行数和删除行数。",
            {"change.patch": patch},
            {"additions": 126, "deletions": 46},
        ),
        case("maximum", "请按 area 分组计算 bytes 最大值。", data, largest),
        case("leaders", "按 area 分组汇总 bytes，取前 2 名。", data, leaders),
        case(
            "filtered_leaders",
            "筛选 bytes 大于 10000 的记录，按 area 分组汇总 bytes，取前 2 名。",
            data,
            dict(sorted(filtered.items(), key=lambda kv: kv[1], reverse=True)[:2]),
        ),
        case("large_count", "筛选 bytes >= 10000，按 area 分组统计行数。", data, large),
        case("small_max", "筛选 bytes 小于 5000，按 area 分组计算 bytes 最大值。", data, small),
    ]


def instruction(item: Record) -> str:
    target = "数值" if type(item["expected"]) is int else "字符串"
    if item["case"] == "patch":
        target = "包含整数 additions 和 deletions 的对象"
    elif isinstance(item["expected"], dict):
        target = (
            "以 area 为键、统计值为整数的对象"
            if item["case"] != "aggregate"
            else "以 area 为键、求和值为整数的对象"
        )
    return (
        item["question"]
        + " 仅处理当前任务，允许读取工作目录的输入文件和使用本地工具，禁止联网和写文件。仅返回 JSON，唯一键 result，值为"
        + target
        + "。"
    )


def execute_codex(
    exe: str, model: str, workspace: Path, item: Record, arm: str, home: Path
) -> Record:
    cmd = [
        exe,
        "exec",
        "--ignore-user-config",
        "--ephemeral",
        "--skip-git-repo-check",
        "--sandbox",
        "read-only",
        "-C",
        str(workspace),
        "--json",
        "--color",
        "never",
        "-m",
        model,
    ]
    if arm in {"mcp", "forced", "legacy"}:
        native = [
            "-B",
            "-X",
            "utf8",
            "-m",
            "atr.mcp_server",
            "--client",
            "codex",
            "--home",
            str(home),
        ]
        if arm != "legacy":
            native += ["--desk", "--workspace", str(workspace)]
            for file in item["files"]:
                native += ["--read", file]
        opts: Record = {
            "command": sys.executable,
            "args": native,
            "cwd": str(ROOT),
            "startup_timeout_sec": 50,
            "enabled_tools": (
                ["atr_search", "atr_run", "atr_skills", "atr_assist"]
                if arm == "legacy"
                else ["atr_execute", "atr_inspect", "atr_discover"]
            ),
        }
        if arm != "legacy":
            opts["tools.atr_execute.approval_mode"] = "approve"
        for k, v in opts.items():
            cmd += ["-c", "mcp_servers.atr." + k + "=" + json.dumps(v)]
    prompt = instruction(item)
    if arm == "forced":
        prompt += " 必须调用 atr_execute 一次，将任务描述传给 prompt。"
    start = time.monotonic()
    try:
        proc = subprocess.run(
            cmd + ["-"],
            input=prompt,
            encoding="utf8",
            errors="replace",
            capture_output=True,
            timeout=180,
        )
    except subprocess.TimeoutExpired:
        return {
            "passed": False,
            "usage": None,
            "error": "timeout",
            "elapsed_ms": round(1000 * (time.monotonic() - start)),
        }
    events = [json.loads(s) for s in proc.stdout.splitlines() if s.startswith("{")]
    done = [e["item"] for e in events if e["type"] == "item.completed"]
    final = [it["text"] for it in done if it["type"] == "agent_message"]
    usage = next((e.get("usage") for e in reversed(events) if e["type"] == "turn.completed"), None)
    try:
        answer = json.loads(final[-1]) if final else None
    except ValueError:
        answer = None
    calls = [it for it in done if it["type"] == "mcp_tool_call"]
    issued = [it.get("tool") for it in calls if it.get("server") == "atr"]
    unexpected = (
        sum(it["type"] in ("file_change", "web_search") for it in done) + len(calls) - len(issued)
    )
    correct = answer == {"result": item["expected"]}
    ok = not proc.returncode and not unexpected and correct
    receipts = []
    for it in calls:
        raw = it.get("result") or {}
        content = raw.get("structured_content") or raw.get("structuredContent") or {}
        data = content.get("result", content)
        receipts.append(
            {
                "call": it.get("status"),
                "outcome": data.get("status"),
                "error": data.get("error"),
                "reason": data.get("reason"),
            }
        )
    if arm == "forced":
        ok = ok and issued == ["atr_execute"] and receipts[0]["outcome"] == "succeeded"
    return dict(
        passed=ok,
        usage=usage,
        elapsed_ms=round((time.monotonic() - start) * 1000),
        unexpected=unexpected,
        atr_calls=issued,
        receipts=receipts,
        correct=correct,
        commands=sum(it["type"] == "command_execution" for it in done),
        error="client_failed" if proc.returncode else None,
    )


def run(exe: str, model: str, item: Record, arm: str, version: str) -> Record:
    with tempfile.TemporaryDirectory(prefix="atr-compare-") as temp:
        workspace = Path(temp) / "inputs"
        workspace.mkdir()
        for name, data in item["files"].items():
            (workspace / name).write_bytes(data)
        home = Path(temp) / "home"
        if arm in {"local", "auto", "present"}:
            from atr.desk import Desk

            start = time.monotonic()
            desk = Desk(home, workspace, task_id="compare", read_paths=list(item["files"]))
            # The host receives the business request. The JSON answer contract belongs
            # to the model layer and is identical for native and presented answers.
            out = desk.ask(item["question"], business_key="answer")
            if out.get("decision") == "DIRECT" and arm in {"auto", "present"}:
                outcome = execute_codex(exe, model, workspace, item, "native", home)
                outcome["route"] = "native"
            elif arm == "present" and out.get("status") == "succeeded":
                from atr.codex_bridge import complete

                context = desk.presentation(item["question"], out)
                prompt = instruction(item)
                answer = complete(Path(exe), prompt, model=model, context=context)
                try:
                    correct = json.loads(answer.get("answer") or "{}") == {
                        "result": item["expected"]
                    }
                except ValueError:
                    correct = False
                outcome = dict(
                    passed=correct and answer["status"] == "succeeded",
                    route="present",
                    operation=out.get("operation"),
                    usage=answer.get("usage"),
                    commands=answer.get("commands"),
                    unexpected=answer.get("unexpected", 0),
                )
            else:
                value = out.get("value")
                if isinstance(item["expected"], dict) and out.get("rows"):
                    field = {
                        "maximum": "max:bytes",
                        "small_max": "max:bytes",
                        "large_count": "count",
                    }.get(item["case"], "sum:bytes")
                    value = {r["area"]: int(r[field]) for r in out["rows"] if field in r}
                if item["case"] == "patch" and out.get("output"):
                    value = {k: out["output"].get(k) for k in ("additions", "deletions")}
                if item["case"] in {"definition", "receipts"}:
                    defs = out.get("output", {}).get("definitions", [])
                    value = defs[0]["line"] if len(defs) == 1 else None
                passed = out.get("status") == "succeeded" and value == item["expected"]
                outcome = dict(
                    passed=passed,
                    route=out.get("decision"),
                    error=out.get("error"),
                    operation=out.get("operation"),
                    unexpected=0,
                    usage={"input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0}
                    if out.get("model_calls") == 0
                    else None,
                )
            outcome["elapsed_ms"] = round((time.monotonic() - start) * 1000)
        else:
            outcome = execute_codex(exe, model, workspace, item, arm, home)
        return dict(
            case=item["case"],
            arm=arm,
            controls=[REV, version, model, "read-only", "fresh", "inventory-v1"],
            **outcome,
        )


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--codex", default=shutil.which("codex.exe") or "codex")
    p.add_argument("--model", required=True)
    p.add_argument("--output", required=True, type=Path)
    p.add_argument(
        "--arms",
        nargs="+",
        required=True,
        choices=["native", "auto", "local", "legacy", "forced", "mcp", "present"],
    )
    p.add_argument("--cases", nargs="+")
    p.add_argument("--jobs", type=int, default=2)
    a = p.parse_args()
    version = subprocess.check_output([a.codex, "--version"], text=True).strip()
    output = a.output
    output.parent.mkdir(exist_ok=True, parents=True)
    results = json.loads(output.read_text(encoding="utf8")) if output.exists() else []
    pending = []
    suite = tasks()
    if a.cases and set(a.cases) - {item["case"] for item in suite}:
        p.error("unknown case")
    if len(a.arms) != len(set(a.arms)) or a.jobs < 1:
        p.error("use distinct arms and positive jobs")
    if any(
        r.get("controls") != [REV, version, a.model, "read-only", "fresh", "inventory-v1"]
        for r in results
    ):
        p.error("controls changed, use a new output file")
    for idx, item in enumerate(suite):
        if a.cases and item["case"] not in a.cases:
            continue
        for arm in a.arms[:: 1 if idx % 2 == 0 else -1]:
            if not any((r["case"], r["arm"]) == (item["case"], arm) for r in results):
                pending.append((item, arm))
    with ThreadPoolExecutor(max_workers=a.jobs) as pool:
        futures = [pool.submit(run, a.codex, a.model, item, arm, version) for item, arm in pending]
        for future in futures:
            row = future.result()
            print(json.dumps(row), flush=True)
            results.append(row)
            tmp = output.with_suffix(".tmp")
            tmp.write_text(json.dumps(results, indent=2) + "\n", encoding="utf8")
            os.replace(tmp, output)
    for arm in a.arms:
        if arm != "native":
            print(json.dumps(summarize(results, arm)))


if __name__ == "__main__":
    main()
