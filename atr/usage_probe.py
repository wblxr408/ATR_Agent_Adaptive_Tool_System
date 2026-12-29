"""Opt-in numeric telemetry. Conversation text is parsed transiently, never saved."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import sys
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

from atr.delivery_metrics import noncached
from atr.usage_attribution import count_workbench, is_atr_mcp

FIELDS = (
    "input_tokens",
    "cached_input_tokens",
    "cache_write_input_tokens",
    "output_tokens",
    "reasoning_output_tokens",
)


def _opaque(value: Any) -> str | None:
    if not isinstance(value, str) or not 1 <= len(value) <= 256:
        return None
    return hashlib.sha256(value.encode()).hexdigest()


def _turn_key(session: str | None, turn_id: Any) -> str | None:
    turn = _opaque(turn_id)
    return _opaque(session + turn) if session and turn else None


def _config(home: Path) -> dict[str, Any]:
    return json.loads((home / "probe.json").read_text(encoding="utf-8"))


def is_enabled(home: Path, now: datetime | None = None) -> bool:
    try:
        config = _config(home)
        instant = now or datetime.now(UTC)
        return config["enabled"] is True and datetime.fromisoformat(
            config["start"]
        ) <= instant < datetime.fromisoformat(config["end"])
    except (OSError, ValueError, TypeError, KeyError):
        return False


_initialized: dict[Path, int] = {}


def _db(home: Path) -> sqlite3.Connection:
    home.mkdir(parents=True, exist_ok=True)
    path = (home / "usage.sqlite3").resolve()
    db = sqlite3.connect(path, timeout=0.3)
    db.row_factory = sqlite3.Row
    try:
        info = path.stat()
        if info.st_size and _initialized.get(path) == info.st_ino:
            return db
        db.executescript("""
    CREATE TABLE IF NOT EXISTS samples (
      source TEXT, item TEXT, client TEXT, timestamp TEXT, model TEXT,
      input_tokens INTEGER, cached_input_tokens INTEGER, cache_write_input_tokens INTEGER,
      output_tokens INTEGER, reasoning_output_tokens INTEGER, known INTEGER,
      PRIMARY KEY(source,item));
    CREATE TABLE IF NOT EXISTS cursors (
      source TEXT PRIMARY KEY, offset INTEGER, state TEXT, atr_seen INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS sample_turns (
      source TEXT, item TEXT, turn_key TEXT, PRIMARY KEY(source,item));
    CREATE TABLE IF NOT EXISTS probe_turns (
      source TEXT, turn_key TEXT, closed INTEGER DEFAULT 0, atr_seen INTEGER DEFAULT 0,
      PRIMARY KEY(source,turn_key));
    CREATE TABLE IF NOT EXISTS hook_turns (turn_key TEXT PRIMARY KEY);
    CREATE TABLE IF NOT EXISTS probe_events (
      id TEXT PRIMARY KEY, timestamp TEXT, client TEXT, kind TEXT,
      tool TEXT, status TEXT, run_id TEXT, duration_ms REAL,
      input_bytes INTEGER, output_bytes INTEGER, context_chars INTEGER, matched INTEGER);
        """)
        _initialized[path] = info.st_ino
    except (OSError, sqlite3.Error):
        db.close()
        raise
    return db


def start_week(
    home: Path, *, now: datetime | None = None, roots: dict[str, list[Path]] | None = None
) -> dict[str, Any]:
    from atr.client_install import write_file

    if (home / "probe.json").exists():
        return _config(home)  # Reinstall/reconnect does not extend an enrollment.
    instant = now or datetime.now(UTC)
    paths = (
        roots
        if roots is not None
        else {
            "codex": [Path.home() / ".codex/sessions", Path.home() / ".codex/archived_sessions"],
            "claude": [Path.home() / ".claude/projects"],
        }
    )
    config = {
        "enabled": True,
        "start": instant.isoformat(),
        "end": (instant + timedelta(days=7)).isoformat(),
        "baseline_start": (instant - timedelta(days=7)).isoformat(),
        "roots": {client: [str(p.resolve()) for p in items] for client, items in paths.items()},
    }
    write_file(home / "probe.json", json.dumps(config, indent=2) + "\n")
    with closing(_db(home)):
        pass
    return config


def record(
    home: Path, client: str, kind: str, *, now: datetime | None = None, **metrics: Any
) -> None:
    """Whitelist numeric fields; telemetry failure must not fail the actual tool."""
    try:
        instant = now or datetime.now(UTC)
        if not is_enabled(home, instant):
            return
        if client not in ("codex", "claude", "unknown") or kind not in (
            "hook",
            "search",
            "run",
            "stop",
            "assist",
            "skills",
        ):
            return

        def identifier(value: Any) -> str:
            return (
                value
                if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,160}", value)
                else ""
            )

        def number(key: str) -> int:
            value = metrics.get(key, 0)
            return min(value, 2**40) if type(value) is int and value >= 0 else 0

        duration = metrics.get("duration_ms", 0)
        duration = (
            min(float(duration), 3600000)
            if isinstance(duration, (int, float)) and 0 <= duration < float("inf")
            else 0
        )
        with closing(_db(home)) as db, db:
            if client == "codex" and kind == "hook" and metrics.get("matched") is True:
                key = _turn_key(_opaque(metrics.get("session_id")), metrics.get("turn_id"))
                if key:
                    db.execute("INSERT OR IGNORE INTO hook_turns VALUES (?)", (key,))
            db.execute(
                "INSERT INTO probe_events VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    uuid4().hex,
                    instant.isoformat(),
                    client,
                    kind,
                    identifier(metrics.get("tool_id")),
                    identifier(metrics.get("status")),
                    identifier(metrics.get("run_id")),
                    duration,
                    number("input_bytes"),
                    number("output_bytes"),
                    number("context_chars"),
                    int(bool(metrics.get("matched", False))),
                ),
            )
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
        return


def _number(value: Any) -> int:
    return value if type(value) is int and 0 <= value < 2**50 else 0


def _model(value: Any) -> str:
    return (
        value
        if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_./:-]{1,128}", value)
        else "unknown"
    )


def _valid_bill(value: Any) -> bool:
    try:
        noncached(value)
        return True
    except ValueError:
        return False


def _observe_turn(
    db: sqlite3.Connection, state: dict[str, Any], source: str, outer: str, payload: dict[str, Any]
) -> None:
    """Link events in protocol order, including actions logged after the last token count."""
    kind = payload.get("type")
    session = state.get("session", source)
    key = _turn_key(session, payload.get("turn_id"))
    if outer == "event_msg" and kind in ("task_started", "turn_started"):
        state["turn"] = key
    elif outer == "turn_context":
        state["model"] = _model(payload.get("model"))
        if key:
            state["turn"] = key
    active = state.get("turn")
    if not active or (key and key != active):
        return
    closed = outer == "event_msg" and kind in ("task_complete", "turn_completed")
    seen = outer == "response_item" and kind == "function_call" and is_atr_mcp(payload)
    if outer == "event_msg" and kind == "item_completed":
        item = payload.get("item")
        if isinstance(item, dict):
            if item.get("type") in ("McpToolCall", "MCPToolCall"):
                seen = is_atr_mcp(item)
            elif item.get("type") == "CommandExecution":
                counts = dict(workbench_calls=0, workbench_failures=0, workbench_unknown=0)
                count_workbench(counts, item, False)
                seen = counts["workbench_calls"] > 0
    if seen or closed:
        db.execute(
            """INSERT INTO probe_turns VALUES (?,?,?,?)
            ON CONFLICT(source,turn_key) DO UPDATE SET
            closed=MAX(closed,excluded.closed), atr_seen=MAX(atr_seen,excluded.atr_seen)""",
            (source, active, int(closed), int(seen)),
        )
    if closed or (outer == "event_msg" and kind in ("task_aborted", "turn_aborted")):
        state.pop("turn", None)


def ingest_file(
    home: Path,
    client: str,
    path: Path,
    *,
    budget: int = 4 * 1024 * 1024,
    line_limit: int = 8 * 1024 * 1024,
) -> dict[str, Any]:
    """Incrementally read allowed JSONL only. Partial final lines remain pending."""
    config = _config(home)
    resolved = path.resolve()
    if not config["enabled"]:
        return {"status": "disabled"}
    if path.suffix != ".jsonl" or not any(
        resolved.is_relative_to(Path(root).resolve()) for root in config["roots"].get(client, [])
    ):
        return {"status": "outside_allowed_roots"}
    source = client + ":" + hashlib.sha256(path.name.encode()).hexdigest()
    low, high = (
        datetime.fromisoformat(config["baseline_start"]),
        datetime.fromisoformat(config["end"]),
    )
    with closing(_db(home)) as db, db, resolved.open("rb") as stream:
        cursor = db.execute("SELECT * FROM cursors WHERE source=?", (source,)).fetchone()
        state: dict[str, Any] = (
            json.loads(cursor["state"])
            if cursor
            else {"model": "unknown", "previous": None, "epoch": 0}
        )
        offset = cursor["offset"] if cursor else 0
        # Freeze legacy cursor attribution. Never relabel older windows on a later invocation.
        atr_seen = cursor["atr_seen"] if cursor else None
        if resolved.stat().st_size < offset:
            offset = 0
            state = {"model": "unknown", "previous": None, "epoch": state["epoch"] + 1}
        stream.seek(offset)
        begin, processed, malformed = offset, 0, 0
        while stream.tell() - begin < budget:
            position = stream.tell()
            if state.get("discarding_line"):
                block = stream.readline(65536)
                if not block:
                    break
                offset = stream.tell()
                if block.endswith(b"\n"):
                    state["discarding_line"] = False
                continue
            line = stream.readline(line_limit + 1)
            if len(line) > line_limit:
                state["oversized_lines"] = state.get("oversized_lines", 0) + 1
                state["discarding_line"] = not line.endswith(b"\n")
                offset = stream.tell()
                continue
            if not line or not line.endswith(b"\n"):
                break
            offset = stream.tell()
            try:
                row = json.loads(line)
                if not isinstance(row, dict):
                    raise ValueError("nonobject")
                payload = row.get("payload") or {}
                if not isinstance(payload, dict):
                    continue
                if client == "codex" and row.get("type") == "session_meta":
                    session = _opaque(payload.get("id"))
                    if session and "session" not in state:
                        state["session"] = session
                        origin = payload.get("source")
                        if isinstance(origin, dict) and isinstance(origin.get("subagent"), dict):
                            spawn = origin["subagent"].get("thread_spawn")
                            if isinstance(spawn, dict) and spawn.get("parent_thread_id"):
                                state["inherited"] = True
                    continue
                if state.get("inherited"):
                    relation = payload.get("turn_attribution")
                    if not (
                        row.get("type") == "event_msg"
                        and payload.get("type") in ("task_started", "turn_started")
                        and isinstance(relation, dict)
                        and relation.get("parent_turn_id")
                        and (
                            not payload.get("thread_id")
                            or _opaque(payload["thread_id"]) == state["session"]
                        )
                    ):
                        continue
                    state.pop("inherited")
                stamp = datetime.fromisoformat(str(row.get("timestamp", "")).replace("Z", "+00:00"))
                if stamp.tzinfo is None:
                    raise ValueError("missing timezone")
                timestamp = stamp.astimezone(UTC).isoformat()
                if client == "codex":
                    if (
                        "session" in state
                        and payload.get("thread_id")
                        and (_opaque(payload["thread_id"]) != state["session"])
                    ):
                        continue
                    if low <= stamp < high:
                        _observe_turn(db, state, source, row.get("type", ""), payload)
                sample: dict[str, int] | None = None
                known = True
                item, model = str(position), state["model"]
                if client == "codex" and payload.get("type") == "token_count":
                    info = payload.get("info") or {}
                    total = info.get("total_token_usage")
                    if not isinstance(total, dict):
                        continue
                    current = {key: _number(total.get(key)) for key in FIELDS}
                    previous = state["previous"]
                    reset = (
                        previous is None
                        or current["input_tokens"] < previous["input_tokens"]
                        or current["output_tokens"] < previous["output_tokens"]
                    )
                    if reset:
                        last = info.get("last_token_usage")
                        known = _valid_bill(last if isinstance(last, dict) else total)
                        sample = (
                            {key: _number(last.get(key)) for key in FIELDS}
                            if isinstance(last, dict)
                            else current
                        )
                        if previous is None and sample != current:
                            state["unattributed_prefix"] = True
                    else:
                        known = state.get("valid_previous", False) and _valid_bill(total)
                        known = known and all(current[k] >= previous[k] for k in FIELDS)
                        sample = {key: max(0, current[key] - previous[key]) for key in FIELDS}
                    state["previous"] = current
                    state["valid_previous"] = _valid_bill(total)
                    if not any(sample.values()):
                        continue
                elif client == "claude" and row.get("type") == "assistant":
                    message = row.get("message") or {}
                    usage = message.get("usage")
                    if not isinstance(usage, dict):
                        continue
                    identity = message.get("id")
                    item = (
                        identity
                        if isinstance(identity, str)
                        and re.fullmatch(r"[A-Za-z0-9_-]{1,160}", identity)
                        else str(position)
                    )
                    model = _model(message.get("model"))
                    cached = _number(usage.get("cache_read_input_tokens"))
                    created = _number(usage.get("cache_creation_input_tokens"))
                    details = usage.get("output_tokens_details") or {}
                    sample = {
                        "input_tokens": _number(usage.get("input_tokens")) + cached + created,
                        "cached_input_tokens": cached,
                        "cache_write_input_tokens": created,
                        "output_tokens": _number(usage.get("output_tokens")),
                        "reasoning_output_tokens": _number(details.get("thinking_tokens"))
                        if isinstance(details, dict)
                        else 0,
                    }
                    content = message.get("content") or []
                    seen = isinstance(content, list) and any(
                        isinstance(part, dict)
                        and part.get("type") == "tool_use"
                        and is_atr_mcp(part)
                        for part in content
                    )
                    state["turn"] = _turn_key(source, item)
                    if low <= stamp < high:
                        db.execute(
                            """INSERT INTO probe_turns VALUES (?,?,1,?)
                            ON CONFLICT(source,turn_key) DO UPDATE SET
                            atr_seen=MAX(atr_seen,excluded.atr_seen)""",
                            (source, state["turn"], int(seen)),
                        )
                if sample is not None and low <= stamp < high:
                    sample_id = str(state["epoch"]) + ":" + item
                    db.execute(
                        """INSERT INTO samples VALUES (?,?,?,?,?,?,?,?,?,?,?)
                        ON CONFLICT(source,item) DO UPDATE SET
                        input_tokens=MAX(input_tokens,excluded.input_tokens),
                        cached_input_tokens=MAX(cached_input_tokens,excluded.cached_input_tokens),
                        cache_write_input_tokens=MAX(cache_write_input_tokens,excluded.cache_write_input_tokens),
                        output_tokens=MAX(output_tokens,excluded.output_tokens),
                        reasoning_output_tokens=MAX(reasoning_output_tokens,excluded.reasoning_output_tokens),
                        known=MAX(known,excluded.known)""",
                        (
                            source,
                            sample_id,
                            client,
                            timestamp,
                            model,
                            *(sample[key] for key in FIELDS),
                            int(known and any(sample.values()) and _valid_bill(sample)),
                        ),
                    )
                    db.execute(
                        "INSERT OR IGNORE INTO sample_turns VALUES (?,?,?)",
                        (source, sample_id, state.get("turn")),
                    )
                    processed += 1
            except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
                malformed += 1
        state["malformed_lines"] = state.get("malformed_lines", 0) + malformed
        db.execute(
            "INSERT INTO cursors VALUES (?,?,?,?) ON CONFLICT(source) DO UPDATE SET offset=excluded.offset,state=excluded.state,atr_seen=excluded.atr_seen",
            (source, offset, json.dumps(state), atr_seen),
        )
    return {
        "status": "collected",
        "samples": processed,
        "pending_bytes": max(0, resolved.stat().st_size - offset),
    }


def reconcile(home: Path) -> dict[str, int]:
    config = _config(home)
    scanned = failed = pending = 0
    for client, roots in config["roots"].items():
        for root in roots:
            for path in Path(root).rglob("*.jsonl"):
                try:
                    if (
                        path.stat().st_mtime
                        < datetime.fromisoformat(config["baseline_start"]).timestamp()
                    ):
                        continue
                    result = ingest_file(home, client, path, budget=2**40)
                    scanned += 1
                    pending += result.get("pending_bytes", 0)
                except (OSError, ValueError, sqlite3.Error):
                    failed += 1
    return {"files_scanned": scanned, "files_failed": failed, "pending_bytes": pending}


@dataclass(slots=True)
class _Aggregate:
    samples: int = 0
    total: int = 0
    net: int | None = 0

    def add(self, total: int, net: int | None) -> None:
        self.samples += 1
        self.total += total
        self.net = self.net + net if self.net is not None and net is not None else None


def _window_usage(db: sqlite3.Connection, client: str, start: str, end: str) -> dict[str, Any]:
    """Count each sample once. Sessions and turns are distinct observational groupings."""
    rows = db.execute(
        """
        SELECT s.*, m.turn_key,
          CASE WHEN h.turn_key IS NOT NULL OR t.atr_seen=1 THEN 1
               WHEN t.closed=1 THEN 0 ELSE -1 END AS turn_seen,
          CASE WHEN m.item IS NULL AND c.atr_seen IN (0,1) THEN c.atr_seen END AS legacy
        FROM samples s
        LEFT JOIN cursors c ON c.source=s.source
        LEFT JOIN sample_turns m ON m.source=s.source AND m.item=s.item
        LEFT JOIN probe_turns t ON t.source=s.source AND t.turn_key=m.turn_key
        LEFT JOIN hook_turns h ON h.turn_key=m.turn_key
        WHERE s.client=? AND s.timestamp>=? AND s.timestamp<?
        """,
        (client, start, end),
    )
    counts = dict.fromkeys(FIELDS, 0)
    unknown = samples = zero = 0
    # One entry per session or session/model. Keep neither the raw payload nor every event.
    sessions: dict[str, _Aggregate] = defaultdict(_Aggregate)
    models: dict[object, dict[str, _Aggregate]] = defaultdict(lambda: defaultdict(_Aggregate))
    turn_counts: dict[int, _Aggregate] = defaultdict(_Aggregate)
    turns: dict[int, set[str]] = defaultdict(set)
    flags: dict[str, set[int]] = defaultdict(set)
    for row in rows:
        samples += 1
        source, seen = row["source"], row["turn_seen"]
        flags[source].add(seen if row["legacy"] is None else row["legacy"])
        usage = {field: row[field] for field in FIELDS}
        try:
            net = noncached(usage) if row["known"] == 1 else None
        except ValueError:
            net = None
        unknown += int(net is None)
        for field in FIELDS:
            counts[field] += usage[field]
        if row["turn_key"]:
            turns[seen].add(row["turn_key"])
        gross = usage["input_tokens"] + usage["output_tokens"]
        zero += int(gross == 0)
        sessions[source].add(gross, net)
        models[row["model"]][source].add(gross, net)
        turn_counts[seen].add(gross, net)

    def summary(group: list[_Aggregate]) -> dict[str, Any]:
        net = sorted(r.net for r in group if r.net is not None)
        valid = len(net) == len(group)
        return dict(
            sessions=len(group),
            total_tokens=sum(r.total for r in group),
            samples=sum(r.samples for r in group),
            net_tokens=sum(net) if valid else None,
            p95_net=net[len(net) - 1 - len(net) // 20] if valid else None,
        )

    cohorts: dict[int, list[_Aggregate]] = defaultdict(list)
    for source, aggr in sessions.items():
        group = flags[source]
        cohorts[1 if 1 in group else min(group)].append(aggr)
    ranked = [
        dict(model=label, **summary(list(entries.values()))) for label, entries in models.items()
    ]
    ranked.sort(
        key=lambda x: (
            x["net_tokens"] is None,
            -(x["net_tokens"] or 0),
            x["model"] is not None,
            x["model"],
        )
    )
    valid = bool(samples) and not unknown
    uncached = counts["input_tokens"] - counts["cached_input_tokens"]
    return dict(
        **counts,
        samples=samples,
        sessions=len(sessions),
        zero_usage_samples=zero,
        incomplete_usage_samples=unknown,
        total_tokens=counts["input_tokens"] + counts["output_tokens"],
        uncached_input_tokens=uncached if valid else None,
        ordinary_input_tokens=uncached - counts["cache_write_input_tokens"] if valid else None,
        noncached=noncached(counts) if valid else None,
        models=ranked,
        session_cohorts=[
            dict(atr_seen=seen, **summary(group)) for seen, group in sorted(cohorts.items())
        ],
        turn_cohorts=[
            dict(
                atr_seen=seen,
                turns=len(turns[seen]),
                samples=item.samples,
                total_tokens=item.total,
                net_tokens=item.net,
            )
            for seen, item in sorted(turn_counts.items())
        ],
    )


def report(home: Path, *, now: datetime | None = None) -> dict[str, Any]:
    config = _config(home)
    with closing(_db(home)) as db:
        db.execute("BEGIN")
        clients = {}
        for client in ("codex", "claude"):
            baseline = _window_usage(db, client, config["baseline_start"], config["start"])
            observed = _window_usage(db, client, config["start"], config["end"])
            clients[client] = {
                "baseline": baseline,
                "observed": observed,
                "token_change_percent": 100 * (observed["noncached"] / baseline["noncached"] - 1)
                if baseline["noncached"] and observed["noncached"] is not None
                else None,
                "gross_token_change_percent": 100
                * (observed["total_tokens"] / baseline["total_tokens"] - 1)
                if baseline["total_tokens"]
                else None,
            }
        events = [
            dict(row)
            for row in db.execute(
                "SELECT * FROM probe_events WHERE timestamp>=? AND timestamp<?",
                (config["start"], config["end"]),
            )
        ]
        runs = [e for e in events if e["kind"] == "run"]
        searches = [e for e in events if e["kind"] == "search"]
        hooks = [e for e in events if e["kind"] == "hook"]
        states = [json.loads(row["state"]) for row in db.execute("SELECT state FROM cursors")]
        return {
            "window": config,
            "complete": (now or datetime.now(UTC)) >= datetime.fromisoformat(config["end"]),
            "clients": clients,
            "atr": {
                "run_attempts": len(runs),
                "distinct_runs": len({e["run_id"] for e in runs if e["run_id"]}),
                "success_attempts": sum(e["status"] == "succeeded" for e in runs),
                "failed_attempts": sum(e["status"] == "failed" for e in runs),
                "searches": len(searches),
                "skill_calls": sum(e["kind"] == "skills" for e in events),
                "search_hits": sum(e["matched"] for e in searches),
                "hook_deliveries": len(hooks),
                "hint_matches": sum(e["matched"] for e in hooks),
                "hint_characters": sum(e["context_chars"] for e in hooks),
                "server_and_hook_duration_ms": sum(e["duration_ms"] for e in events),
                "input_payload_bytes": sum(e["input_bytes"] for e in events),
                "output_payload_bytes": sum(e["output_bytes"] for e in events),
                "by_client": {
                    client: sum(e["client"] == client for e in runs)
                    for client in ("codex", "claude", "unknown")
                },
            },
            "coverage": {
                "sources": len(states),
                "malformed_lines": sum(s.get("malformed_lines", 0) for s in states),
                "oversized_lines": sum(s.get("oversized_lines", 0) for s in states),
                "sources_with_unattributed_prefix": sum(
                    bool(s.get("unattributed_prefix")) for s in states
                ),
                "unattributed_child_sources": sum(bool(s.get("inherited")) for s in states),
            },
            "cost_savings_usd": None,
            "causal_savings_proven": False,
            "limitations": [
                "Local usage logs are not provider bills; missing/zero counters do not prove free usage.",
                "Before/after workload and model differences prevent a causal savings claim.",
                "Hook characters and JSON payload bytes are not token measurements.",
                "No matched task quality or no-ATR counterfactual was measured.",
                "ATR flags mean observed (1), none seen on a completed turn (0) or unknown (-1).",
                "Legacy source flags cannot establish turn attribution or adoption by the model.",
            ],
        }


def render(data: dict[str, Any]) -> str:
    def display(value: int | None) -> str:
        return str(value) if value is not None else "未知"

    lines = [
        "# ATR 一周使用量比较",
        "",
        f"本次从 {data['window']['start']} 观测至 {data['window']['end']}（UTC，不含结束时刻）。",
        "已满一周。" if data["complete"] else "尚未满一周，当前总量与完整基线无法直接比较。",
        "非缓存用量按输入扣除缓存读取，再加输出。缓存写入与推理已包含在内。",
        "",
        "| 客户端 | 前7天非缓存 Token | 本周非缓存 Token | 本周会话 | 变化 |",
        "|---|---:|---:|---:|---:|",
    ]
    for client, item in data["clients"].items():
        change = item["token_change_percent"]
        change_text = (
            (f"{change:+.1f}%" if change is not None else "基线不足")
            if data["complete"]
            else "未满期"
        )
        lines.append(
            f"| {client} | {display(item['baseline']['noncached'])} | "
            f"{display(item['observed']['noncached'])} | {item['observed']['sessions']} | {change_text} |"
        )
    lines.extend(
        [
            "",
            "## 本周逐轮归属",
            "",
            "| 客户端 | 是否观测到 ATR | 可归属轮数 | 样本 | 非缓存 Token |",
            "|---|---|---:|---:|---:|",
        ]
    )
    labels = {-1: "未知", 0: "未观测到", 1: "已观测到"}
    for client, item in data["clients"].items():
        for row in item["observed"]["turn_cohorts"]:
            lines.append(
                f"| {client} | {labels[row['atr_seen']]} | {row['turns']} | {row['samples']} | "
                f"{display(row['net_tokens'])} |"
            )
    a = data["atr"]
    lines.extend(
        [
            "",
            "ATR 调用记录只能说明本轮有工具活动，无法证明模型采用了结果。旧记录缺少轮次的计入未知。",
            f"服务端记录 {a['run_attempts']} 次尝试，涉及 {a['distinct_runs']} 次不同运行。成功 {a['success_attempts']} 次，失败 {a['failed_attempts']} 次。",
            f"检索 {a['searches']} 次，命中 {a['search_hits']} 次。提示钩子运行 {a['hook_deliveries']} 次，匹配 {a['hint_matches']} 次，注入 {a['hint_characters']} 个字符。",
            f"服务与钩子计时合计 {a['server_and_hook_duration_ms']:.1f} ms，未覆盖全部进程启动、客户端和模型用时。",
            "",
            "费用节省未知，缺失计数不记作免费。缺少相同任务的无 ATR 对照与质量验收，不能将前后变化归因于 ATR。",
            "",
            "本机保存数值、模型与来源标识，不保存提示词、代码或工具参数。格式变化、日志截断及供应商计数缺失都会影响覆盖。",
            "",
            "## 采集覆盖",
            "",
            json.dumps(data["coverage"], ensure_ascii=False),
        ]
    )
    return "\n".join(lines) + "\n"


def stop_week(
    home: Path, *, codex: Path | None = None, claude: Path | None = None
) -> dict[str, Any]:
    """Disable enrollment and remove only this home's dedicated collection hooks."""
    from atr.client_install import write_file

    config = _config(home)
    config["enabled"] = False
    write_file(home / "probe.json", json.dumps(config, indent=2) + "\n")
    for path in (
        (codex or Path.home() / ".codex") / "hooks.json",
        (claude or Path.home() / ".claude") / "settings.json",
    ):
        if not path.exists():
            continue
        value = json.loads(path.read_text(encoding="utf-8-sig"))
        for event in ("Stop", "SessionEnd", "SubagentStop"):
            groups = value.get("hooks", {}).get(event, [])
            for group in groups:
                group["hooks"] = [
                    h
                    for h in group.get("hooks", [])
                    if not (
                        "-m atr.usage_probe --home " in h.get("command", "")
                        and str(home.resolve()) in h["command"]
                    )
                ]
            groups[:] = [g for g in groups if g.get("hooks")]
            if not groups:
                value.get("hooks", {}).pop(event, None)
        write_file(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n")
    return config


def main() -> int:
    from atr.client_install import default_native_home, write_file

    parser = argparse.ArgumentParser(description="Bounded local ATR usage observation")
    parser.add_argument("--home", type=Path, default=default_native_home())
    parser.add_argument("--client", choices=["codex", "claude", "unknown"], default="unknown")
    parser.add_argument("command", choices=["start", "report", "status", "stop", "hook"])
    args = parser.parse_args()
    if args.command == "start":
        value = start_week(args.home)
        value = {**value, "scan": reconcile(args.home)}
    elif args.command == "stop":
        value = stop_week(args.home)
    elif args.command == "status":
        value = _config(args.home)
    elif args.command == "hook":
        try:
            config = _config(args.home)
            if not config["enabled"] or datetime.now(UTC) >= datetime.fromisoformat(config["end"]):
                print("{}")
                return 0
            event = json.loads(sys.stdin.buffer.read(262145))
            if isinstance(event, dict):
                for key in ("transcript_path", "agent_transcript_path"):
                    if isinstance(event.get(key), str):
                        ingest_file(args.home, args.client, Path(event[key]))
                record(args.home, args.client, "stop")
        except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
            pass
        value = {}
    else:
        scan = reconcile(args.home)
        value = report(args.home)
        value["coverage"].update(scan)
        write_file(
            args.home / "weekly-report.json", json.dumps(value, ensure_ascii=False, indent=2) + "\n"
        )
        write_file(args.home / "weekly-report.md", render(value))
    sys.stdout.buffer.write((json.dumps(value, ensure_ascii=False) + "\n").encode())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
