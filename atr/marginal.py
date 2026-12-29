"""Host-only evidence for withholding one operation within an exact reviewed workflow.

A contrast is attached to an existing delivery review. It never creates a bill,
grants permission, or updates an individual operation's routing history.
"""

from __future__ import annotations

import os
import re
import sqlite3
import time
from itertools import groupby
from pathlib import Path
from typing import Any, NamedTuple

from atr import adaptive
from atr.delivery_metrics import COUNTERS, noncached
from atr.desktop_trial import OPERATIONS

Row = dict[str, Any]
_MODES = ("off", "auto", "minus")


class _Step(NamedTuple):
    operation: str
    route: str
    contract: str
    outcome: str
    turn: int


def _trace(
    db: sqlite3.Connection, thread: str, cwd: Path, item: Row, target: str, minus: bool, now: float
) -> list[_Step]:
    prefix = "wb3:" + adaptive.key(os.path.normcase(str(cwd))) + ":"
    records = db.execute(
        "SELECT operation,route,expected,outcome,started,closed FROM runs WHERE thread=? "
        "ORDER BY started,rowid LIMIT 33",
        (thread,),
    ).fetchall()
    if (
        not 1 <= len(records) <= 32
        or not now - adaptive.WINDOW <= records[0]["started"] <= records[-1]["started"] <= now
        or records[-1]["started"] - records[0]["started"] > adaptive.LEASE
    ):
        raise ValueError
    steps: list[_Step] = []
    for r, event in zip(records, item["local_operations"], strict=True):
        turn = event.get("turn")
        marker = r["expected"]
        contract = marker[len(prefix) :]
        allowed = ("withheld",) if minus and r["operation"] == target else ("computed", "failed")
        if (
            not r["closed"]
            or r["outcome"] not in allowed
            or not marker.startswith(prefix)
            or not re.fullmatch("[0-9a-f]{64}", contract)
            or type(turn) is not int
            or not 1 <= turn <= len(item["meter"]["turns"])
            or (steps and turn < steps[-1].turn)
            or event.get("delegated")
        ):
            raise ValueError
        steps.append(_Step(r["operation"], r["route"], contract, r["outcome"], turn))
    if [(s.operation, s.outcome) for s in steps] != [
        (r["operation"], r["outcome"]) for r in item["local_operations"]
    ]:
        raise ValueError
    return steps


def _grade(item: Row, enabled: bool) -> tuple[int, bool, int, str]:
    cost, passed = adaptive._billed(item)
    binding, meter = item["assignment"], item["meter"]
    turns = meter["turns"]
    settings = [(t["model"], t["effort"], t.get("turn_trigger")) for t in turns]
    if (
        binding["isolated"] is not True
        or binding["prompts_matched"] is not True
        or not binding["guide_events"]
        or any(g is not enabled for g in binding["guide_events"])
        or meter.get("atr_mcp")
        or item.get("submit_receipts")
        or not enabled
        and (meter["workbench_calls"] or item["local_operations"])
        or not settings
        or not all(m and e for m, e, _ in settings)
    ):
        raise ValueError
    hit = turns[0]["first_request_cached"]
    if (
        type(hit) is not int
        or not 0 <= hit <= meter["usage"]["cached_input_tokens"]
        or meter["cold_start_estimate"] != cost + hit
    ):
        raise ValueError
    profile = adaptive.key(
        item["name"], settings, sorted(item["checks"]), sorted(item.get("diagnostics", {}))
    )
    return cost, passed, cost + hit, profile


def _window(item: Row, first: int) -> tuple[int, int]:
    """Compare deliveries from the intervention turn, including all subsequent recovery."""
    meter = item["meter"]
    turns = meter["turns"]
    if len(turns) != len(item["by_turn"]) or any(
        sum(t["usage"].get(k, 0) for t in turns) != meter["usage"].get(k, 0) for k in COUNTERS
    ):
        raise ValueError
    cost = 0
    for i, t in enumerate(turns, 1):
        amount = noncached(t["usage"])
        if (
            t["turn"] != i
            or t["done"] is not True
            or t["receipts"] <= 0
            or t["receipts"] != t["last_usage_checks"]
            or t["noncached"] != amount
        ):
            raise ValueError
        if i >= first:
            cost += amount
    anchor = turns[first - 1]
    hit = anchor["first_request_cached"]
    if type(hit) is not int or not 0 <= hit <= min(
        anchor["usage"]["cached_input_tokens"], anchor["first_request_input"]
    ):
        raise ValueError
    return cost, cost + hit


def _window_schema(db: sqlite3.Connection) -> bool:
    return any(r[1] == "from_turn" for r in db.execute("PRAGMA table_info(marginals)"))


def advice(db: sqlite3.Connection, flow: str, operation: str, now: float) -> str:
    """Use two consecutive corroborated reviews, never skip a missing or neutral result."""
    if not flow.startswith("flow:") or not _window_schema(db):
        return "observe"
    votes = db.execute(
        """SELECT m.vote, m.profile FROM reviews r LEFT JOIN marginals m
           ON m.candidate=r.candidate AND m.control=r.control AND m.flow=r.route
           AND m.at=r.at AND m.operation=? AND m.from_turn IS NOT NULL
           WHERE r.route=? AND r.at BETWEEN ? AND ?
           ORDER BY r.at DESC,r.rowid DESC LIMIT 2""",
        (operation, flow, now - adaptive.WINDOW, now),
    ).fetchall()
    if (
        len(votes) == 2
        and tuple(votes[0]) == tuple(votes[1])
        and votes[0][0] in ("prefer", "direct")
    ):
        return str(votes[0][0])
    return "observe"


def _insert(
    db: sqlite3.Connection,
    pair: Row,
    group: dict[str, Row],
    ids: dict[str, str],
    paths: dict[str, Path],
    now: float,
) -> Row | None:
    target = pair["withheld"]
    calls = group["auto"]["meter"]["workbench_calls"]
    if (
        type(calls) is not int
        or calls <= 0  # A launcher-only trace supplies whole-delivery evidence only.
        or target not in OPERATIONS
        or pair["identified"] is not True
        or pair["native_comparable"] is not True
    ):
        return None
    a, b, c = (ids[k] for k in _MODES)
    native, full, minus = (_grade(group[k], k != "off") for k in _MODES)
    if native[3] != full[3] or full[3] != minus[3]:
        return None
    if (
        db.execute("SELECT 1 FROM runs WHERE thread=?", (a,)).fetchone()
        or db.execute("SELECT 1 FROM reviews WHERE control=? OR candidate=?", (c, c)).fetchone()
    ):
        return None
    trace = adaptive._combination(db, b, paths["auto"])
    if not trace or not trace[0].startswith("flow:"):
        return None
    flow = trace[0]
    review = db.execute(
        """SELECT at FROM reviews WHERE route=? AND control=? AND candidate=?
           AND baseline=? AND usable=? AND cost=? AND passed=? AND at BETWEEN ? AND ?""",
        (flow, a, b, native[0], native[1], full[0], full[1], now - adaptive.WINDOW, now),
    ).fetchone()
    if not review:
        return None
    on = _trace(db, b, paths["auto"], group["auto"], target, False, now)
    off = _trace(db, c, paths["minus"], group["minus"], target, True, now)
    active = [s for s in on if s.operation == target]
    held = [s for s in off if s.operation == target]
    successes = sum(s.outcome == "computed" for s in active)

    # Repeated attempts may differ in count. Keep every attempt in the costs
    # and in the full route. Only compare the same ordered calculation contracts.
    def contracts(steps: list[_Step]) -> list[tuple[str, str]]:
        return [k for k, _ in groupby((s.route, s.contract) for s in steps)]

    if (
        not successes
        or not held
        or successes != pair["computed_calls"]
        or len(held) != pair["withheld_calls"]
        or contracts(active) != contracts(held)
    ):
        return None
    delta, cold = minus[0] - full[0], minus[2] - full[2]
    first = active[0].turn
    if held[0].turn != first:
        return None
    prior = group["auto"]["by_turn"][: first - 1]
    if prior != group["minus"]["by_turn"][: first - 1] or any(
        t["passed"] is not True or t["correct"] != t["possible"] for t in prior
    ):
        return None
    spent, uncached = _window(group["auto"], first)
    alternate, alternate_cold = _window(group["minus"], first)
    effect, effect_cold = alternate - spent, alternate_cold - uncached
    profile = adaptive.key(full[3], [s.turn for s in on])
    reason = "comparable"
    if on[-1].operation != target:
        reason = "nonterminal"
    elif len(active) != 1:
        # Removing several occurrences does not isolate the effect of the last one.
        reason = "repeated_target"
    elif on[:-1] != off[: -len(held)] or off[-len(held) :] != held:
        reason = "different_branch"
    elif effect * effect_cold < 0:
        reason = "cache_reversal"
    vote = "observe"
    if reason == "comparable":
        if full[1] != minus[1]:
            vote = "prefer" if full[1] else "direct"
        elif full[1] and effect * effect_cold > 0:
            vote = "prefer" if effect > 0 else "direct"
    # Regrade an unwindowed pre-release record only against its original three
    # threads, identical bills and review. Never rewrite a verified window.
    inserted = db.execute(
        """INSERT OR IGNORE INTO marginals
           (flow,operation,control,candidate,withheld,at,profile,delta,cold_delta,
            reason,vote,from_turn,window_delta,window_cold_delta)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(candidate) DO UPDATE SET
             profile=excluded.profile,reason=excluded.reason,vote=excluded.vote,
             from_turn=excluded.from_turn,window_delta=excluded.window_delta,
             window_cold_delta=excluded.window_cold_delta
           WHERE from_turn IS NULL AND flow=excluded.flow AND operation=excluded.operation
             AND control=excluded.control AND withheld=excluded.withheld AND at=excluded.at
             AND delta=excluded.delta AND cold_delta=excluded.cold_delta""",
        (
            flow,
            target,
            a,
            b,
            c,
            review[0],
            profile,
            delta,
            cold,
            reason,
            vote,
            first,
            effect,
            effect_cold,
        ),
    ).rowcount
    if not inserted:
        return None
    return dict(
        name=pair["name"],
        trial=pair["trial"],
        operation=target,
        auto_calls=len(active),
        withheld_calls=len(held),
        conditional=reason == "comparable",
        reason=reason,
        delta=delta,
        cold_delta=cold,
        from_turn=first,
        window_delta=effect,
        window_cold_delta=effect_cold,
        vote=vote,
        advice=advice(db, flow, target, now),
    )


def record(
    home: Path, rows: dict[str, list[Row]], manifest: list[Row], contrasts: Row
) -> list[Row]:
    """Attach verified interventions to matching host reviews, at most once per thread."""
    if not (home / adaptive.DB).is_file():
        return []
    root = Path.cwd()
    result = []
    try:
        index = {(r["name"], r["trial"], arm): r for arm in rows for r in rows[arm]}
        ids = {(m["name"], m["trial"], m["mode"]): adaptive.key(m["id"]) for m in manifest}
        paths = {(m["name"], m["trial"], m["mode"]): root / m["dir"] for m in manifest}
        if (
            len(index) != sum(map(len, rows.values()))
            or index.keys() != ids.keys()
            or len(ids) != len(manifest)
            or len(set(ids.values())) != len(ids)
            or len(set(paths.values())) != len(paths)
            or any(not p.is_relative_to(root) or p.resolve() != p for p in paths.values())
        ):
            return []
    except (OSError, TypeError, ValueError, KeyError):
        return []
    with adaptive.connect(home.resolve(), create=False) as db:
        db.execute("BEGIN IMMEDIATE")
        now = time.time()
        db.execute("""CREATE TABLE IF NOT EXISTS marginals(
            flow TEXT, operation TEXT, control TEXT UNIQUE, candidate TEXT PRIMARY KEY,
            withheld TEXT UNIQUE, at REAL, profile TEXT, delta INTEGER, cold_delta INTEGER,
            reason TEXT, vote TEXT, from_turn INTEGER, window_delta INTEGER,
            window_cold_delta INTEGER)""")
        if not _window_schema(db):
            db.execute("ALTER TABLE marginals ADD COLUMN from_turn INTEGER")
            db.execute("ALTER TABLE marginals ADD COLUMN window_delta INTEGER")
            db.execute("ALTER TABLE marginals ADD COLUMN window_cold_delta INTEGER")
        db.execute("DELETE FROM marginals WHERE at<? OR at>?", (now - adaptive.WINDOW, now))
        for pair in contrasts.get("pairs", []):
            try:
                keys = [(pair["name"], pair["trial"], arm) for arm in _MODES]
                event = _insert(
                    db,
                    pair,
                    {k[2]: index[k] for k in keys},
                    {k[2]: ids[k] for k in keys},
                    {k[2]: paths[k] for k in keys},
                    now,
                )
                if event:
                    result.append(event)
            except (KeyError, ValueError, TypeError, IndexError, OverflowError):
                continue
        db.execute("""DELETE FROM marginals WHERE rowid IN (
            SELECT rowid FROM marginals ORDER BY at DESC,rowid DESC LIMIT -1 OFFSET 2000)""")
    return result
