"""Paired, unmodified user requests through native Codex, with the installed hook."""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from scripts import native_cases

Row = dict[str, Any]


def _cost(row: Row) -> int:
    u = row["usage"]
    return int(u["input_tokens"] - u["cached_input_tokens"] + u["output_tokens"])


def _paired_costs(pairs: dict[str, dict[str, Row]]) -> Row:
    # A case and all its repeats are one sampling unit. Report a sensitivity
    # interval for this task mix, not a population or future savings guarantee.
    tasks: dict[str, list[int]] = {}
    wins = 0
    for pair in pairs.values():
        before, after = _cost(pair["off"]), _cost(pair["auto"])
        totals = tasks.setdefault(pair["off"]["name"], [0, 0])
        totals[0] += before
        totals[1] += after
        wins += int(after < before)
    costs = [tasks[key] for key in sorted(tasks)]
    result: Row = dict(
        tasks=len(tasks),
        cheaper_tasks=sum(b < a for a, b in costs),
        cheaper_pairs=wins,
        saving_ci95=None,
    )
    if len(tasks) > 1 and all(a for a, _ in costs):
        rng = random.Random(101)
        savings = []
        for _ in range(10000):
            sample = rng.choices(costs, k=len(costs))
            savings.append(1 - sum(b for _, b in sample) / sum(a for a, _ in sample))
        savings.sort()
        result["saving_ci95"] = [savings[249], savings[9749]]
    return result


def summarize(rows: list[Row]) -> Row:
    pairs: dict[str, dict[str, Row]] = {}
    gaps: list[str] = []
    lost: list[str] = []
    gained: list[str] = []
    for row in rows:
        key = row["name"] + "#" + str(row["trial"])
        arm = row["arm"]
        pair = pairs.setdefault(key, {})
        if arm in pair or arm not in ("auto", "off"):
            gaps.append(key + ":duplicate")
        pair[arm] = row
    result: Row = {"gaps": gaps, "lost": lost, "gained": gained, "pairs": len(pairs)}
    for key, pair in pairs.items():
        if (
            set(pair) != {"auto", "off"}
            or not pair["auto"].get("controls")
            or pair["auto"]["controls"] != pair["off"].get("controls")
        ):
            gaps.append(key)
        elif pair["off"]["passed"] != pair["auto"]["passed"]:
            (gained if pair["auto"]["passed"] else lost).append(key)
    for arm in ("off", "auto"):
        items = [p[arm] for p in pairs.values() if arm in p]
        gross = cache = out = cost = 0
        incomplete = False
        for r in items:
            u = r.get("usage") or {}
            hook = r.get("hook") or {}
            if hook.get("mode") != arm or (arm == "off" and hook.get("bytes") != 0):
                gaps.append(r["name"] + ":" + arm + ":hook")
            if (
                not all(
                    type(u.get(k)) is int and u[k] >= 0
                    for k in ("input_tokens", "cached_input_tokens", "output_tokens")
                )
                or u["cached_input_tokens"] > u["input_tokens"]
            ):
                gaps.append(r["name"] + ":" + arm + ":usage")
                incomplete = True
                continue
            gross += u["input_tokens"]
            cache += u["cached_input_tokens"]
            out += u["output_tokens"]
        cost = gross - cache + out
        passed = sum(r["passed"] is True for r in items)
        elapsed = sorted(r["elapsed_ms"] for r in items)
        result[arm] = dict(
            passed=passed,
            noncached=cost if not incomplete else None,
            input=gross,
            cache=cache,
            uncached_input=gross - cache,
            output=out,
            per_success=cost / passed if passed and not incomplete else None,
            correct=sum(sum(v is True for v in r["checks"].values()) for r in items),
            possible=sum(len(r["checks"]) for r in items),
            p95_ms=elapsed[math.ceil(0.95 * len(elapsed)) - 1] if elapsed else None,
            elapsed_ms=sum(elapsed),
            commands=sum(r.get("commands", 0) for r in items),
            actions=sum(r.get("commands", 0) + len(r.get("tools", [])) for r in items),
            runtime_errors=sum(r.get("runtime_errors", 0) for r in items),
            unexpected=sum(r["unexpected"] for r in items),
            delivered=sum(bool((r.get("hook") or {}).get("evidence")) for r in items),
        )
    before, after = result["off"], result["auto"]
    saved = (
        1 - after["noncached"] / before["noncached"] if not gaps and before["noncached"] else None
    )
    result["saving"] = saved
    result.update(_paired_costs(pairs) if saved is not None else {"saving_ci95": None})
    result["verdict"] = (
        "incomplete"
        if saved is None
        else "sample_improved"
        if saved > 0
        and after["uncached_input"] < before["uncached_input"]
        and after["passed"] == len(pairs)
        and not lost
        and after["correct"] >= before["correct"]
        and not after["unexpected"]
        and after["delivered"] == len(pairs)
        and before["actions"] > 0
        and after["actions"] <= 0.8 * before["actions"]
        and after["elapsed_ms"] <= 0.8 * before["elapsed_ms"]
        and not before["runtime_errors"]
        and not after["runtime_errors"]
        and after["p95_ms"] <= before["p95_ms"]
        else "hold"
    )
    return result


def attempt(
    case: Row,
    arm: str,
    trial: int,
    exe: str,
    model: str,
    version: str,
    work: Path,
    *,
    compact_paths: bool = False,
) -> Row:
    prompt = case["prompt"]
    with tempfile.TemporaryDirectory(prefix="atr-measure-") as audit:
        folder = Path(audit)
        env = os.environ.copy()
        env.pop("PYTHONPATH", None)
        env.pop("ATR_NATIVE_MODE", None)
        env["ATR_NATIVE_MEASURE"] = folder.name
        cmd = [
            exe,
            "exec",
            "--ephemeral",
            "--skip-git-repo-check",
            "--json",
            "--color",
            "never",
            "-C",
            str(work),
            "-m",
            model,
            "-c",
            'web_search="disabled"',
        ]
        if arm == "off":
            env["ATR_NATIVE_MODE"] = "off"
            cmd += ["-c", "mcp_servers.atr.enabled=false"]
            if compact_paths:
                cmd += ["--disable", "compress_skill_paths"]
        t = time.monotonic()
        events = []
        error = None
        try:
            proc = subprocess.run(
                [*cmd, "-"],
                cwd=work,
                env=env,
                input=prompt,
                encoding="utf8",
                errors="replace",
                capture_output=True,
                timeout=300,
            )
            events = [json.loads(line) for line in proc.stdout.splitlines() if line.startswith("{")]
            if proc.returncode:
                error = "client_failed"
        except subprocess.TimeoutExpired:
            error = "timeout"
        elapsed = round((time.monotonic() - t) * 1000)
        hook_path = folder / "hook.json"
        hook = json.loads(hook_path.read_text(encoding="utf8")) if hook_path.is_file() else None
        items = [e["item"] for e in events if e.get("type") == "item.completed"]
        turns = [e.get("usage") for e in events if e.get("type") == "turn.completed"]
        texts = [it["text"] for it in items if it["type"] == "agent_message"]
        commands = [it for it in items if it["type"] == "command_execution"]
        failures = sum(
            "failed to create unified exec process" in str(it.get("aggregated_output", "")).lower()
            for it in commands
        )
        calls = [
            (it.get("server"), it.get("tool")) for it in items if it["type"] == "mcp_tool_call"
        ]
        unexpected = sum(
            it["type"] in ("web_search", "collab_tool_call", "dynamic_tool_call") for it in items
        )
        unexpected += sum(name not in ("atr", "node_repl") for name, tool in calls)
        outputs = set(case.get("outputs", []))
        for it in items:
            if it["type"] == "file_change":
                unexpected += int(not outputs or not it.get("changes"))
                for change in it.get("changes", []):
                    updated = (work / change["path"]).resolve()
                    unexpected += int(updated.parent != work or updated.name not in outputs)
        observed = {path.name for path in work.iterdir()}
        intact = (
            not (observed - set(case["files"]) - outputs)
            and all(
                not p.is_symlink()
                and not p.is_junction()
                and p.is_file()
                and p.stat().st_nlink == 1
                and p.stat().st_size < 2**21
                for p in work.iterdir()
            )
            and all(
                (work / n).is_file() and (work / n).read_bytes() == b
                for n, b in case["files"].items()
                if n not in outputs
            )
        )
        unexpected += int(not intact)
        warnings = [
            next(
                (
                    key
                    for key in (
                        "deprecated",
                        "mcp",
                        "hook",
                        "sandbox",
                        "auth",
                        "skill",
                        "config",
                        "plugin",
                        "retry",
                    )
                    if key in str(it.get("message", "")).lower()
                ),
                "other",
            )
            for it in items
            if it["type"] == "error"
        ]
        try:
            answer = json.loads(texts[-1]) if texts else {}
        except ValueError:
            answer = {}
        if "verify" in case:
            checks = case["verify"](work) if intact else {"valid_workspace": False}
        else:
            checks = case["check"](answer if isinstance(answer, dict) else {})
        return dict(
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
            ],
            passed=bool(checks) and all(checks.values()) and not error and not unexpected,
            elapsed_ms=elapsed,
            usage=turns[0] if len(turns) == 1 else None,
            hook=hook,
            checks=checks,
            commands=len(commands),
            runtime_errors=failures,
            unexpected=unexpected,
            workspace_changed=not intact,
            extra_events=[
                it["type"]
                for it in items
                if it["type"] in ("web_search", "collab_tool_call", "dynamic_tool_call")
            ],
            tools=calls,
            client_warnings=len(warnings),
            warning_categories=warnings,
            error=error,
        )


def run_pair(
    case: Row, index: int, trial: int, opts: argparse.Namespace, version: str
) -> list[Row]:
    arms = ("off", "auto") if (index + trial) % 2 else ("auto", "off")
    rows = []
    for arm in arms:
        with tempfile.TemporaryDirectory(prefix="atr-task-") as work:
            cwd = Path(work).resolve()
            for name, body in case["files"].items():
                (cwd / name).write_bytes(body)
            row = attempt(
                case,
                arm,
                trial,
                opts.codex,
                opts.model,
                version,
                cwd,
                compact_paths=getattr(opts, "compact_paths", False),
            )
            print(json.dumps(row, ensure_ascii=False), flush=True)
            rows.append(row)
    return rows


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--summary", action="store_true")
    p.add_argument("--codex", default="codex")
    p.add_argument("--model", default="gpt-6.3-astra")
    p.add_argument("--jobs", type=int, default=2)
    p.add_argument("--trials", type=int, default=1)
    p.add_argument(
        "--compact-paths",
        action="store_true",
        help="Compare the installed compressed skill catalog and ATR with both disabled",
    )
    suites = p.add_mutually_exclusive_group()
    suites.add_argument("--holdout", action="store_true")
    suites.add_argument("--delivery", action="store_true")
    suites.add_argument("--validation", action="store_true")
    suites.add_argument("--full", action="store_true")
    p.add_argument("--names", nargs="+")
    a = p.parse_args()
    if a.summary:
        print(json.dumps(summarize(json.loads(a.output.read_text(encoding="utf8")))))
        return
    if a.output.exists() or min(a.jobs, a.trials) < 1:
        p.error("use a new results path and positive counts")
    a.output.parent.mkdir(exist_ok=True, parents=True)
    version = subprocess.check_output([a.codex, "--version"], text=True).strip()
    if a.compact_paths:
        features = subprocess.check_output(
            [a.codex, "features", "list"], text=True, encoding="utf8"
        )
        if not any(
            line.split()[:1] == ["compress_skill_paths"] and line.split()[-1] == "true"
            for line in features.splitlines()
        ):
            p.error("this client profile is not using compressed skill paths")
    suite = native_cases.holdout() if a.holdout else native_cases.cases()
    if a.delivery or a.full:
        from scripts.native_delivery import deliveries

        suite = deliveries() if a.delivery else [*suite, *native_cases.holdout(), *deliveries()]
    if a.validation or a.full:
        from scripts.native_validation import validation

        suite = validation() if a.validation else [*suite, *validation()]
    if a.names and set(a.names) - {c["name"] for c in suite}:
        p.error("unknown case")
    rows = []
    for trial in range(1, a.trials + 1):
        with ThreadPoolExecutor(max_workers=a.jobs) as pool:
            waiting = [
                pool.submit(run_pair, c, i, trial, a, version)
                for i, c in enumerate(suite)
                if not a.names or c["name"] in a.names
            ]
            for task in as_completed(waiting):
                rows += task.result()
                with tempfile.NamedTemporaryFile(
                    mode="w", encoding="utf8", dir=a.output.parent, delete=False
                ) as f:
                    json.dump(rows, f, indent=2)
                os.replace(f.name, a.output)
    print(json.dumps(summarize(rows)))


if __name__ == "__main__":
    main()
