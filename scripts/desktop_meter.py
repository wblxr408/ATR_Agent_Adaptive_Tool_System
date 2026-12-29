"""Read an explicitly selected desktop thread. Export only measurements and safe labels."""

from __future__ import annotations

import argparse
import json
import os
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from atr.delivery_metrics import (
    COUNTERS,
    diagnostics_pass,
    diagnostics_valid,
    effective_cost,
    noncached,
    savings,
)
from atr.usage_attribution import count_workbench, is_atr_mcp

Row = dict[str, Any]
ACTIONS = (
    "commands",
    "mcp",
    "atr_mcp",
    "agents",
    "other_calls",
    "errors",
    "command_failures",
    "mcp_failures",
    "workbench_calls",
    "workbench_help",
    "workbench_failures",
    "workbench_unknown",
    "receipts",
    "last_usage_checks",
)
ZERO = dict.fromkeys(COUNTERS, 0)


def _rollout(home: Path, thread_id: str) -> Path | None:
    """Use the thread's UUIDv7 creation date, including local midnight offsets."""
    if not re.fullmatch(
        "[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}", thread_id
    ):
        return None
    date = datetime.fromtimestamp(int(thread_id.replace("-", "")[:12], 16) / 1000, UTC)
    folders = [
        home / "sessions" / (date + timedelta(days=d)).strftime("%Y/%m/%d") for d in (0, -1, 1)
    ]
    matches = []
    for base in [*folders, home / "archived_sessions"]:
        if base.resolve() != base:
            continue
        for p in base.glob(f"rollout-*-{thread_id}.jsonl"):
            if p.resolve() == p and p.is_file() and p.stat().st_nlink == 1:
                matches.append(p)
    return matches[0] if len(matches) == 1 else None


def _usage(total: Row) -> dict[str, int]:
    noncached(total)
    return {k: total.get(k, 0) for k in COUNTERS}


def _check_last(info: Row, previous: Row, total: Row, row: Row, issues: list[str]) -> None:
    if total == previous or info.get("last_token_usage") is None:
        return
    row["last_usage_checks"] += 1
    if _usage(info["last_token_usage"]) != {k: total[k] - previous[k] for k in COUNTERS}:
        issues.append("last_usage_mismatch")


def _charge(row: Row, usage: dict[str, int] | None) -> None:
    row["usage"] = usage
    row["uncached_input"] = None
    row["noncached"] = None
    row["cache_rate"] = None
    if usage is not None:
        net = usage["input_tokens"] - usage["cached_input_tokens"]
        row.update(uncached_input=net, noncached=noncached(usage))
        if usage["input_tokens"]:
            row["cache_rate"] = usage["cached_input_tokens"] / usage["input_tokens"]


def _category(item: Row) -> str:
    name = str(item.get("name", "")).split(".")[-1]
    ns = str(item.get("namespace", ""))
    if name in {"spawn_agent", "followup_task", "send_message_to_thread", "create_thread"}:
        return "agents"
    if name.startswith("mcp__") or ns.startswith("mcp__"):
        return "mcp"
    if name in {"exec_command", "shell", "shell_command", "local_shell", "exec"}:
        return "commands"
    return "other_calls"


def _linked(
    home: Path,
    parent: str | None,
    key: str,
    turns: dict[str, Row],
    issues: list[str],
    visited: set[str],
) -> None:
    """Verify each distinct desktop response and follow only attested child turns.

    A child file contains the copied prefix of its parent and possibly siblings.
    Parent and sibling threads may all share the same root_turn_id.
    """
    if key in visited or len(visited) >= 64:
        issues.append("agent_link_ambiguous")
        return
    visited.add(key)
    path = _rollout(home, key)
    if not path:
        issues.append("missing_subagent")
        return
    owners: dict[str, Row] = {}
    attributed: set[str] = set()
    links: dict[str, dict[str, Row]] = {}
    seen: set[tuple[str, str]] = set()
    records: dict[str, Row] = {}
    charges: dict[str, tuple[Any, ...]] = {}
    cumulative = ZERO.copy()
    last_count = None
    latest: Row | None = None
    with path.open("rb") as stream:
        header = json.loads(stream.readline())
        if header["type"] != "session_meta" or header["payload"].get("id") != key:
            issues.append("wrong_thread")
            return
        if parent is not None:
            if (
                header["payload"]["source"]["subagent"]["thread_spawn"]["parent_thread_id"]
                != parent
            ):
                issues.append("wrong_parent")
                return
        for line in stream:
            if not line.endswith(b"\n"):
                issues.append("truncated")
                break
            if b"token_usage_record" not in line and b"event_msg" not in line:
                continue
            event = json.loads(line)
            payload = event["payload"]
            outer, kind = event["type"], payload.get("type")
            turn = payload.get("turn_id")
            if outer == "event_msg" and kind in ("task_started", "turn_started"):
                pid = (
                    turn
                    if parent is None
                    else (payload.get("turn_attribution") or {}).get("parent_turn_id")
                )
                if pid not in turns:
                    continue
                if turn in owners:
                    issues.append("ambiguous_start")
                    continue
                attributed.add(pid)
                owners[turn] = turns[pid]
                latest = owners[turn]
                records[turn] = {
                    "usage": ZERO.copy(),
                    "root": payload.get("root_turn_id"),
                    "done": False,
                }
                continue
            if payload.get("thread_id", key) != key:
                continue
            if outer == "event_msg" and kind == "token_count" and latest and payload.get("info"):
                observed = _usage(payload["info"]["total_token_usage"])
                if parent is not None:
                    _check_last(payload["info"], last_count or ZERO, observed, latest, issues)
                last_count = observed
                continue
            if turn not in owners:
                if outer == "token_usage_record":
                    issues.append("unattributed_usage")
                continue
            record, owner = records[turn], owners[turn]
            if outer == "token_usage_record":
                if payload["root_turn_id"] != record["root"]:
                    issues.append("wrong_root")
                    continue
                response = payload["response_id"]
                part = _usage(payload["usage"])
                turn_total = _usage(payload["turn_token_usage"])
                thread_total = _usage(payload["thread_token_usage"])
                receipt = (turn, part, turn_total, thread_total)
                if response in charges:
                    if receipt != charges[response]:
                        issues.append("conflicting_receipt")
                    continue
                charges[response] = receipt
                owner["receipts"] += 1
                for counter in COUNTERS:
                    record["usage"][counter] += part[counter]
                    cumulative[counter] += part[counter]
                if record["usage"] != turn_total or cumulative != thread_total:
                    issues.append("receipt_mismatch")
            if outer != "event_msg":
                continue
            if kind in ("task_complete", "turn_completed"):
                record["done"] = True
                continue
            if kind != "item_completed":
                continue
            item = payload["item"]
            cat = item["type"]
            if cat == "SubAgentActivity" and item["kind"] in ("started", "interacted"):
                child = item["agent_thread_id"]
                # A reply to the attested immediate parent is not a delegation.
                # Its model receipts are already charged to the current child.
                if parent is not None and child == parent and item["kind"] == "interacted":
                    continue
                relations = links.setdefault(child, {})
                if turn not in relations:
                    relations[turn] = owner
                    owner["agent_turns"] += 1
                continue
            if cat not in ("CommandExecution", "McpToolCall", "MCPToolCall"):
                continue
            if (cat, item["id"]) in seen:
                continue
            seen.add((cat, item["id"]))
            failed = item.get("status") == "failed" or item.get("exit_code") not in (0, None)
            if cat == "CommandExecution":
                owner["commands"] += 1
                owner["command_failures"] += int(failed)
                count_workbench(owner, item, failed)
            else:
                owner["mcp"] += 1
                owner["atr_mcp"] += int(is_atr_mcp(item))
                owner["mcp_failures"] += int(failed)
    if last_count is not None and last_count != cumulative:
        issues.append("receipt_mismatch")
    if not records or attributed != turns.keys():
        issues.append("unattributed_agent_turn")
    for t, rec in records.items():
        owner = owners[t]
        if not rec["done"] or not rec["usage"]["input_tokens"]:
            issues.append("unfinished_receipt")
        elif parent is None:
            if owner["usage"] != rec["usage"]:
                issues.append("receipt_mismatch")
        else:
            for counter in COUNTERS:
                owner["agent_usage"][counter] += rec["usage"][counter]
    for child, assigned in links.items():
        _linked(home, key, child, assigned, issues, visited)


class StudyBinding:
    """Transient identity check. Never export prompts, directory names or delegation IDs."""

    def __init__(self, root: Path, prompts: list[str]):
        self.root = root
        self.prompts = prompts
        self.valid = True
        self.turns = 0
        self.matches = 0
        self.trigger: str | None = None
        self._origin: str | None = None
        self.guides: list[bool] = []
        self.children: set[str] = set()
        self._windows: list[tuple[int, float, float]] = []

    def close_window(self, turn: int, start: datetime, end: datetime) -> None:
        """Retain UTC instants only in memory. Elapsed durations may exclude idle time."""
        if start.tzinfo is not None and end.tzinfo is not None and start < end:
            self._windows.append((turn, start.timestamp(), end.timestamp()))

    def turn_for(self, started: Any) -> int | None:
        """Never guess between overlapping turns, including a shared endpoint."""
        if type(started) not in (int, float):
            return None
        matches = [turn for turn, begin, end in self._windows if begin <= started <= end]
        return matches[0] if len(matches) == 1 else None

    def check_root(self, cwd: Any) -> None:
        # Treat paths in transcripts as data. Do not follow them.
        if not isinstance(cwd, str) or Path(cwd) != self.root:
            self.valid = False

    def begin(self, trigger: Any) -> None:
        if self.matches != self.turns:
            self.valid = False
        expected = "app_tool_create_thread" if not self.turns else "app_tool_send_message"
        if trigger not in (None, expected):
            self.valid = False
        self.trigger = trigger
        self.turns += 1

    def observe(self, outer: str, data: Row, turn: str) -> None:
        if outer == "turn_context" and "cwd" in data:
            self.check_root(data["cwd"])
        if (
            outer == "response_item"
            and data.get("role") == "user"
            and isinstance(data.get("content"), list)
        ):
            for item in data["content"]:
                if not isinstance(item, dict) or item.get("type") != "input_text":
                    continue
                block = item.get("text")
                if isinstance(block, str) and block.startswith("# AGENTS.md instructions\n"):
                    self.guides.append("<!-- atr-local:start -->" in block)
        if not self.valid or outer != "event_msg":
            return
        kind = data.get("type")
        if kind == "user_message":
            if self.trigger is not None:
                self.valid = False
                return
            message = data.get("message")
        elif kind == "item_completed" and self.trigger is not None:
            item = data.get("item", {})
            if (
                item.get("type") != "FunctionCallOutput"
                or item.get("namespace") != "codex_app"
                or item.get("name") not in ("create_thread", "send_message_to_thread")
            ):
                return
            op = "create_thread" if self.turns == 1 else "send_message_to_thread"
            envelope = item.get("output")
            match = (
                re.fullmatch(
                    r"<codex_delegation>\s*<source_thread_id>"
                    r"([a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12})</source_thread_id>\s*"
                    r"<input>(.*)</input>\s*</codex_delegation>",
                    envelope,
                    re.S,
                )
                if isinstance(envelope, str)
                else None
            )
            if (
                item["name"] != op
                or data.get("turn_id") != turn
                or not match
                or self._origin not in (None, match[1])
            ):
                self.valid = False
                return
            self._origin = match[1]
            message = match[2]
        else:
            return
        if (
            self.turns > len(self.prompts)
            or self.matches != self.turns - 1
            or message != self.prompts[self.turns - 1]
        ):
            self.valid = False
            return
        self.matches += 1

    @property
    def matched(self) -> bool:
        return self.valid and self.turns == self.matches == len(self.prompts) > 0


def _read(
    file: Path,
    key: str,
    turns: list[Row],
    issues: list[str],
    home: Path,
    binding: StudyBinding | None = None,
) -> None:
    previous = ZERO.copy()
    current: Row | None = None
    start: datetime | None = None
    active_id = None
    seen: set[str] = set()
    calls: set[str] = set()
    by_id: dict[str, Row] = {}
    modern = False
    with file.open("rb") as stream:
        header = json.loads(stream.readline())
        if header["type"] != "session_meta" or header["payload"].get("id") != key:
            issues.append("wrong_thread")
            return
        if binding:
            binding.check_root(header["payload"].get("cwd"))
        for line in stream:
            if not line.endswith(b"\n"):
                issues.append("truncated")
                break
            if (
                b'"token_usage_record"' in line
                and json.loads(line).get("type") == "token_usage_record"
            ):
                modern = True
            # Only selected protocol metadata is retained.
            if not any(tag in line for tag in (b"event_msg", b"response_item", b"turn_context")):
                continue
            event = json.loads(line)
            payload = event["payload"]
            outer, kind = event["type"], payload.get("type")
            if outer == "event_msg" and kind in {"task_started", "turn_started"}:
                active_id = payload.get("turn_id")
                if current is not None or not active_id or active_id in seen:
                    issues.append("ambiguous_start")
                seen.add(active_id)
                trigger = (payload.get("turn_attribution") or {}).get("turn_trigger")
                if binding:
                    binding.begin(trigger)
                current = {
                    "turn": len(turns) + 1,
                    "done": False,
                    "elapsed_ms": None,
                    "agent_noncached": 0,
                    "user_messages": 0,
                    "user_message_events": 0,
                    "hook_events": 0,
                    "turn_trigger": trigger
                    if trigger in {"app_tool_create_thread", "app_tool_send_message"}
                    else None,
                    **dict.fromkeys(ACTIONS, 0),
                }
                _charge(current, None)
                turns.append(current)
                by_id[active_id] = current
                start = datetime.fromisoformat(event["timestamp"])
                calls.clear()
                continue
            if outer == "event_msg" and kind == "token_count":
                info = payload.get("info")
                if info is None:
                    continue
                total = _usage(info["total_token_usage"])
                if total == previous:
                    continue
                if current is None:
                    issues.append("unattributed_usage")
                    continue
                _check_last(info, previous, total, current, issues)
                delta = {k: total[k] - previous[k] for k in COUNTERS}
                # First actual parent request, before tool results or spawned work.
                current.setdefault("first_request_cached", delta["cached_input_tokens"])
                current.setdefault("first_request_input", delta["input_tokens"])
                if (
                    any(v < 0 for v in delta.values())
                    or delta["cached_input_tokens"] > delta["input_tokens"]
                ):
                    issues.append("counter_reset")
                    continue
                usage = current["usage"] or ZERO
                _charge(current, {k: usage[k] + v for k, v in delta.items()})
                previous = total
                continue
            if current is None:
                continue
            if payload.get("turn_id", active_id) != active_id:
                issues.append("wrong_turn")
                continue
            if binding and isinstance(active_id, str):
                binding.observe(outer, payload, active_id)
            if outer == "event_msg" and kind == "user_message":
                current["user_message_events"] += 1
            elif outer == "response_item" and kind == "message" and payload.get("role") == "user":
                current["user_messages"] += 1
            elif outer == "event_msg" and str(kind).startswith("hook_"):
                current["hook_events"] += 1
            elif outer == "turn_context":
                model = payload.get("model")
                if isinstance(model, str) and re.fullmatch(
                    r"gpt-[0-9.]+(?:-(?:astra|sol|luna|terra|codex))?", model
                ):
                    current["model"] = model
                if payload.get("effort") in {"low", "medium", "high", "xhigh", "max", "ultra"}:
                    current["effort"] = payload["effort"]
            elif outer == "response_item" and kind in {
                "function_call",
                "custom_tool_call",
                "local_shell_call",
                "web_search_call",
            }:
                call = payload.get("call_id")
                if call and call in calls:
                    continue
                if call:
                    calls.add(call)
                cat = "commands" if kind == "local_shell_call" else _category(payload)
                current[cat] += 1
                current["atr_mcp"] += int(is_atr_mcp(payload))
            elif outer == "event_msg" and kind in {"error", "stream_error", "model_rerouted"}:
                current["errors"] += 1
                issues.append("runtime_error")
            elif outer == "event_msg" and kind in {
                "task_complete",
                "turn_completed",
                "turn_aborted",
                "task_aborted",
            }:
                assert start is not None
                end = datetime.fromisoformat(event["timestamp"])
                elapsed = round((end - start).total_seconds() * 1000)
                if elapsed < 0:
                    issues.append("invalid_time")
                duration = payload.get("duration_ms")
                current["elapsed_ms"] = (
                    duration if type(duration) is int and duration >= 0 else elapsed
                )
                current["done"] = kind in {"task_complete", "turn_completed"}
                if binding and current["done"]:
                    binding.close_window(current["turn"], start, end)
                current = None
    if not modern:
        if any(t["agents"] for t in turns):
            issues.append("agent_usage_unknown")
        return
    for row in turns:
        row.update(commands=0, mcp=0, atr_mcp=0, agent_turns=0, agent_usage=ZERO.copy())
    visited: set[str] = set()
    _linked(home, None, key, by_id, issues, visited)
    if binding and not issues:
        binding.children = visited - {key}
    for row in turns:
        if row["agents"] and not row["agent_turns"]:
            issues.append("agent_usage_unknown")
        row["agents"] = row["agent_turns"]
        child = row["agent_usage"]
        row["agent_noncached"] = noncached(child)
        if row["usage"] is not None:
            _charge(row, {k: row["usage"][k] + child[k] for k in COUNTERS})


def measure(
    thread_id: str,
    expected_turns: int,
    *,
    home: Path | None = None,
    binding: StudyBinding | None = None,
) -> Row:
    """Never assign a zero price to missing bills, cancelled runs or delegated work."""
    turns: list[Row] = []
    issues: list[str] = []
    root = home or Path(os.getenv("CODEX_HOME", str(Path.home() / ".codex")))
    try:
        path = _rollout(root.resolve(), thread_id)
        if path:
            _read(path, thread_id, turns, issues, root.resolve(), binding)
        else:
            issues.append("no_unique_rollout")
    except (OSError, OverflowError, ValueError, AttributeError, TypeError, KeyError):
        issues.append("invalid_rollout")
    if not turns or len(turns) != expected_turns:
        issues.append("wrong_turn_count")
    if not all(t["done"] for t in turns):
        issues.append("unfinished")
    if not all(t["usage"] and t["usage"]["input_tokens"] > 0 for t in turns):
        issues.append("missing_usage")
    if binding and issues:
        binding.children.clear()
    output: Row = dict(
        complete=not issues,
        issues=sorted(set(issues)),
        turns=turns,
        agent_noncached=sum(t["agent_noncached"] for t in turns) if not issues else None,
        elapsed_ms=sum(t["elapsed_ms"] or 0 for t in turns),
        **{k: sum(t[k] for t in turns) for k in ACTIONS},
    )
    totals = {k: sum(t["usage"][k] for t in turns) for k in COUNTERS} if not issues else None
    _charge(output, totals)
    # Sensitivity only. Never substitute this estimate for metered noncached tokens.
    output["cold_start_estimate"] = (
        output["noncached"] + turns[0]["first_request_cached"]
        if totals and turns and "first_request_cached" in turns[0]
        else None
    )
    return output


def _scores(items: list[Row]) -> Row:
    checks = [v for r in items for v in r["checks"].values()]
    diagnostics = [
        v for r in items if diagnostics_valid(r) for v in r.get("diagnostics", {}).values()
    ]
    correct = sum(v is True for v in checks)
    paid = all(r["meter"]["complete"] for r in items)
    passed = sum(
        r["meter"]["complete"]
        and bool(r["checks"])
        and all(v is True for v in r["checks"].values())
        and diagnostics_pass(r)
        for r in items
    )
    result: Row = dict(
        passed=passed,
        attempts=len(items),
        correct=correct,
        possible=len(checks),
        diagnostics_correct=sum(v is True for v in diagnostics),
        diagnostics_possible=len(diagnostics),
        quality=correct / len(checks) if checks else None,
        completion=passed / len(items) if items else None,
        agent_noncached=sum(r["meter"]["agent_noncached"] for r in items) if paid else None,
    )
    for k in ("elapsed_ms", *ACTIONS):
        # Previously archived observations did not identify the MCP server.
        result[k] = (
            sum(r["meter"][k] for r in items) if all(k in r["meter"] for r in items) else None
        )
    totals = (
        {k: sum(r["meter"]["usage"][k] for r in items) for k in COUNTERS}
        if items and paid
        else None
    )
    _charge(result, totals)
    result["per_success"] = effective_cost(result["noncached"], passed)
    return result


def compare(off: list[Row], auto: list[Row]) -> Row:
    """A row contains name, trial, meter and checks. Retain failed attempts in both arms."""
    a, b = _scores(off), _scores(auto)
    out: Row = dict(
        off=a,
        auto=b,
        saving=None,
        saving_per_success=None,
        quality_gain=None,
        completion_gain=None,
        verdict="incomplete",
    )
    left, right = ({(r["name"], r["trial"]): r for r in rows} for rows in (off, auto))
    if any("assignment" in r for r in off + auto) and not all(
        r.get("assignment", {}).get("isolated") is True
        and r["meter"].get("receipts", 0) > 0
        and r["meter"]["receipts"] == r["meter"].get("last_usage_checks")
        for r in off + auto
    ):
        return out
    if (
        not a["noncached"]
        or not b["noncached"]
        or len(left) != len(off)
        or len(right) != len(auto)
        or left.keys() != right.keys()
    ):
        return out
    for key, r in left.items():
        s = right[key]
        if not r["checks"] or r["checks"].keys() != s["checks"].keys():
            return out
        if any(type(v) is not bool for side in (r, s) for v in side["checks"].values()):
            return out
        if (
            not diagnostics_valid(r)
            or not diagnostics_valid(s)
            or r.get("diagnostics", {}).keys() != s.get("diagnostics", {}).keys()
        ):
            return out

        def controls(rec: Row) -> list[tuple[Any, Any, Any]]:
            return [
                (t.get("model"), t.get("effort"), t.get("turn_trigger"))
                for t in rec["meter"]["turns"]
            ]

        control = controls(r)
        if control != controls(s) or any(not (m and e) for m, e, _ in control):
            return out
    out["saving"] = 1 - b["noncached"] / a["noncached"]
    out["saving_per_success"] = savings(a["per_success"], b["per_success"])
    out["quality_gain"] = b["quality"] - a["quality"]
    out["completion_gain"] = b["completion"] - a["completion"]
    out["verdict"] = (
        "sample_improved"
        if (
            out["saving"] > 0
            and b["uncached_input"] < a["uncached_input"]
            and b["completion"] == 1
            and out["quality_gain"] > 0
            and out["completion_gain"] > 0
        )
        else "hold"
    )
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("thread_id")
    parser.add_argument("--turns", type=int, required=True)
    args = parser.parse_args()
    print(json.dumps(measure(args.thread_id, args.turns)))


if __name__ == "__main__":
    main()
