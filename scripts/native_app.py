"""Measure paired native desktop app-server turns with the installed user profile."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import subprocess
import tempfile
import time
from collections import deque
from pathlib import Path
from typing import Any

from scripts import native_cases
from scripts.measure_native import summarize
from scripts.native_delivery import deliveries
from scripts.native_validation import validation

Row = dict[str, Any]


class SessionError(Exception):
    """Safe failure label for a session. Do not log server messages or command output."""


def _usage(total: Row) -> Row | None:
    # One turn on an empty ephemeral thread. "last" covers only one model request.
    keys = {
        "input_tokens": "inputTokens",
        "cached_input_tokens": "cachedInputTokens",
        "output_tokens": "outputTokens",
        "reasoning_output_tokens": "reasoningOutputTokens",
        "total_tokens": "totalTokens",
    }
    values: Row = {key: total.get(field) for key, field in keys.items()}
    values["cache_write_input_tokens"] = total.get("cacheWriteInputTokens", 0)
    if any(type(v) is not int or v < 0 for v in values.values()):
        return None
    if values["cached_input_tokens"] > values["input_tokens"] or not values["input_tokens"]:
        return None
    return values


async def _turn(
    proc: asyncio.subprocess.Process,
    cwd: Path,
    model: str,
    prompt: str,
    row: Row,
    outputs: set[str],
    thread: Row,
) -> str:
    reader, writer = proc.stdout, proc.stdin
    assert reader and writer
    pending: deque[Row] = deque()

    async def send(message: Row) -> None:
        writer.write(json.dumps(message).encode() + b"\n")
        await writer.drain()

    async def receive() -> Row:
        line = await reader.readline()
        if not line:
            raise SessionError("disconnected")
        message: Row = json.loads(line)
        if "id" in message and "method" in message:
            raise SessionError("server_request")
        return message

    async def rpc(number: int, method: str, params: Row) -> Row:
        await send({"id": number, "method": method, "params": params})
        while True:
            message = await receive()
            if message.get("id") == number:
                if "error" in message:
                    raise SessionError(method + "_failed")
                return dict(message["result"])
            if number >= 3 and "method" in message:
                pending.append(message)

    request_id = 4 if thread else 3
    if not thread:
        await rpc(1, "initialize", {"clientInfo": {"name": "native_measure", "version": "1.0.0"}})
        await send({"method": "initialized", "params": {}})
        session = await rpc(2, "thread/start", {"cwd": str(cwd), "ephemeral": True, "model": model})
        if session["model"] != model:
            raise SessionError("model_mismatch")
        thread.update(session["thread"])
        if Path(session["cwd"]).resolve() != cwd:
            raise SessionError("workspace_mismatch")
        if thread["ephemeral"] is not True or thread["turns"] != []:
            raise SessionError("not_fresh_thread")
        row["controls"].extend(
            [
                thread["cliVersion"],
                session.get("modelProvider"),
                session.get("reasoningEffort"),
                (session.get("sandbox") or {}).get("type"),
                session.get("approvalPolicy"),
            ]
        )
    turn = await rpc(
        request_id,
        "turn/start",
        {
            "threadId": thread["id"],
            "input": [{"type": "text", "text": prompt}],
        },
    )
    turn_id = turn["turn"]["id"]
    answer = ""
    while True:
        event = pending.popleft() if pending else await receive()
        method, data = event.get("method"), event.get("params") or {}
        if data.get("threadId") != thread["id"]:
            continue
        if method == "turn/completed" and data["turn"]["id"] == turn_id:
            if data["turn"]["status"] != "completed":
                raise SessionError("turn_failed")
            return answer
        if data.get("turnId") != turn_id:
            continue
        if method == "thread/tokenUsage/updated":
            total = (data.get("tokenUsage") or {}).get("total")
            row["usage"] = _usage(total) if isinstance(total, dict) else None
            row["usage_error"] = None if row["usage"] else "invalid_total"
        elif method == "model/rerouted":
            raise SessionError("model_rerouted")
        elif method == "item/completed":
            item = data["item"]
            kind = item["type"]
            if kind == "agentMessage":
                answer = item["text"]
            elif kind == "commandExecution":
                row["commands"] += 1
                row["runtime_errors"] += int(
                    "failed to create unified exec process"
                    in str(item.get("aggregatedOutput", "")).lower()
                )
            elif kind == "mcpToolCall":
                row["tools"].append((item.get("server"), item.get("tool")))
                row["unexpected"] += int(item.get("server") not in ("atr", "node_repl"))
            elif kind == "fileChange":
                changes = item.get("changes") or []
                if not changes or any(
                    (cwd / change["path"]).resolve() not in {cwd / name for name in outputs}
                    for change in changes
                ):
                    row["extra_events"].append(kind)
                    row["unexpected"] += 1
            elif kind in {
                "webSearch",
                "collabAgentToolCall",
                "dynamicToolCall",
                "imageGeneration",
            }:
                row["extra_events"].append(kind)
                row["unexpected"] += 1


def _intact(cwd: Path, files: Row, outputs: set[str]) -> bool:
    changed = ({p.name for p in cwd.iterdir()} - outputs != set(files) - outputs) or any(
        p.is_symlink()
        or p.is_junction()
        or not p.is_file()
        or p.stat().st_nlink != 1
        or p.stat().st_size >= 2**21
        or (
            p.name not in outputs
            and (p.stat().st_size != len(files[p.name]) or p.read_bytes() != files[p.name])
        )
        for p in cwd.iterdir()
    )
    return not changed


def _verify_delivery(cwd: Path, case: Row) -> Row:
    if not _intact(cwd, case["files"], set(case["outputs"])):
        return {"valid_workspace": False}
    if "delivery_files" not in case:
        return dict(case["verify"](cwd))
    # The single-turn grader requires exactly its own inputs and deliverables.
    # The full workspace and read-only first-turn files were checked above.
    with tempfile.TemporaryDirectory(prefix="atr-grade-") as folder:
        view = Path(folder).resolve()
        for name in set(case["delivery_files"]) | set(case["outputs"]):
            if (cwd / name).is_file():
                (view / name).write_bytes((cwd / name).read_bytes())
        return dict(case["verify"](view))


async def _attempt(
    case: Row, arm: str, trial: int, exe: str, version: str, model: str, compact_paths: bool
) -> Row:
    with (
        tempfile.TemporaryDirectory(prefix="atr-task-") as work,
        tempfile.TemporaryDirectory(prefix="atr-measure-") as audit,
    ):
        cwd = Path(work).resolve()
        outputs = set(case.get("outputs", []))
        for name, body in case["files"].items():
            (cwd / name).write_bytes(body)
        env = os.environ.copy()
        env.pop("PYTHONPATH", None)
        env.pop("ATR_NATIVE_MODE", None)
        env["ATR_NATIVE_MEASURE"] = Path(audit).name
        cmd = [exe, "app-server", "--stdio"]
        if arm == "off":
            env["ATR_NATIVE_MODE"] = "off"
            cmd += ["-c", "mcp_servers.atr.enabled=false"]
            if compact_paths:
                cmd += ["--disable", "compress_skill_paths"]
        row: Row = dict(
            name=case["name"],
            domain=case["domain"],
            trial=trial,
            arm=arm,
            controls=[
                native_cases.REV,
                version,
                model,
                "user-profile",
                "ephemeral",
                "compact-paths" if compact_paths else "v2",
                "app-server",
            ],
            commands=0,
            runtime_errors=0,
            tools=[],
            unexpected=0,
            extra_events=[],
            usage=None,
            usage_error="missing_token_usage",
            error=None,
        )
        start = time.monotonic()
        answer = ""
        proc = None
        try:
            async with asyncio.timeout(300):
                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    cwd=cwd,
                    env=env,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                    limit=16 * 1024**2,
                )
                thread: Row = {}
                if first := case.get("prelude"):
                    row["controls"].append("two-turn")
                    prior = await _turn(proc, cwd, model, first["prompt"], row, set(), thread)
                    try:
                        initial = json.loads(prior)
                    except ValueError:
                        initial = {}
                    before = first["check"](initial if isinstance(initial, dict) else {})
                    row["prior_checks"] = {"prior_" + k: v for k, v in before.items()}
                    row["first_usage"] = row["usage"]
                    if not row["usage"]:
                        raise SessionError("first_usage_missing")
                    if not _intact(cwd, case["files"], set()):
                        raise SessionError("first_workspace_changed")
                    receipt = Path(audit) / "hook.json"
                    if receipt.is_file():
                        receipt.rename(receipt.with_name("first.json"))
                    # The app-server reports a cumulative thread total at the end of each turn.
                    row.update(usage=None, usage_error="second_usage_missing")
                answer = await _turn(proc, cwd, model, case["prompt"], row, outputs, thread)
                if (
                    "first_usage" in row
                    and row["usage"]
                    and any(row["usage"][k] < v for k, v in row["first_usage"].items())
                ):
                    raise SessionError("noncumulative_usage")
        except SessionError as exc:
            row["error"] = str(exc)
        except TimeoutError:
            row["error"] = "timeout"
        except (OSError, KeyError, ValueError, AttributeError, TypeError) as exc:
            row["error"] = type(exc).__name__
        finally:
            row["elapsed_ms"] = round((time.monotonic() - start) * 1000)
            if proc and proc.stdin:
                proc.stdin.close()
                if proc.returncode is None:
                    try:
                        await asyncio.wait_for(proc.wait(), 3)
                    except TimeoutError:
                        proc.kill()
                        await proc.communicate()
        if row["error"]:
            row.update(usage=None, usage_error="incomplete_turn")
        try:
            parsed = json.loads(answer)
        except ValueError:
            parsed = {}
        hook = Path(audit) / "hook.json"
        row["hook"] = json.loads(hook.read_text(encoding="utf8")) if hook.is_file() else None
        files = case["files"]
        if "prelude" in case:
            earlier = hook.with_name("first.json")
            first_hook = json.loads(earlier.read_text(encoding="utf8")) if earlier.is_file() else {}
            last = row["hook"]
            if first_hook.get("mode") != arm or not last:
                row["hook"] = None
            else:
                row["hook"] = dict(
                    mode=last["mode"],
                    bytes=first_hook["bytes"] + last["bytes"],
                    evidence=bool(first_hook.get("evidence") and last.get("evidence")),
                    ms=first_hook.get("ms", 0) + last.get("ms", 0),
                    turns=[first_hook, last],
                )
        changed = not _intact(cwd, files, outputs)
        row["unexpected"] += int(changed)
        row["workspace_changed"] = changed
        if "verify" in case:
            checks = _verify_delivery(cwd, case)
        else:
            checks = case["check"](parsed if isinstance(parsed, dict) else {})
        checks.update(row.pop("prior_checks", {}))
        row["checks"] = checks
        row["passed"] = (
            bool(checks) and all(checks.values()) and not row["error"] and not row["unexpected"]
        )
        return row


async def run_pair(
    case: Row, exe: str, version: str, model: str, *, trial: int = 1, compact_paths: bool = False
) -> list[Row]:
    arms = ("off", "auto") if trial % 2 else ("auto", "off")
    return [await _attempt(case, arm, trial, exe, version, model, compact_paths) for arm in arms]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--name",
        choices=("latency", "gate", "release_study", "failure_map", "cost_patch", "timing_report"),
        default="latency",
    )
    parser.add_argument("--codex", type=Path, default=shutil.which("codex.exe"))
    parser.add_argument("--model", default="gpt-6.3-astra")
    parser.add_argument("--trials", type=int, default=1)
    parser.add_argument("--compact-paths", action="store_true")
    parser.add_argument(
        "--conversation",
        action="store_true",
        help="Analyze then deliver in the same desktop thread",
    )
    args = parser.parse_args()
    if args.output.exists() or args.trials < 1:
        parser.error("use a new output path and a positive trial count")
    if not args.codex or not args.codex.resolve().match(
        "WindowsApps/OpenAI.Codex_*/app/resources/codex.exe"
    ):
        parser.error("specify the WindowsApps OpenAI.Codex package executable with --codex")
    exe = str(args.codex.resolve())
    version = subprocess.check_output([exe, "--version"], text=True).strip()
    if args.compact_paths:
        features = subprocess.check_output([exe, "features", "list"], encoding="utf8")
        if not any(
            line.split()[:1] == ["compress_skill_paths"] and line.split()[-1] == "true"
            for line in features.splitlines()
        ):
            parser.error("this client profile is not using compressed skill paths")
    reverse = args.name in ("release_study", "failure_map", "timing_report")
    if args.name in ("cost_patch", "timing_report"):
        suite = deliveries()
    else:
        suite = validation() if reverse else native_cases.cases()
    case = next(c for c in suite if c["name"] == args.name)
    if args.conversation:
        if "verify" not in case:
            parser.error("conversation requires cost_patch or timing_report")
        key = "billing" if args.name == "cost_patch" else "latency"
        first = next(c for c in native_cases.cases() + native_cases.holdout() if c["name"] == key)
        if any(case["files"].get(n, b) != b for n, b in first["files"].items()):
            parser.error("conflicting files in conversation")
        case = dict(
            case,
            name=key + "_" + case["name"],
            prelude=first,
            delivery_files=case["files"],
            files=first["files"] | case["files"],
        )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    rows = []
    with args.output.open("x", encoding="utf8") as stream:
        # Balance the order across tasks in each domain even with just one pair.
        for trial in range(1 + int(reverse), args.trials + 1 + int(reverse)):
            pair = asyncio.run(
                run_pair(
                    case, exe, version, args.model, trial=trial, compact_paths=args.compact_paths
                )
            )
            for row in pair:
                print(json.dumps(row), flush=True)
            rows.extend(pair)
        json.dump(rows, stream, indent=2)
    print(json.dumps(summarize(rows)))


if __name__ == "__main__":
    main()
