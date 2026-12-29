"""Read-only advice about presentation of an already requested delivery.

Only the grading host attaches a turn to an existing review. A first-turn
difference is a property of the paired deliveries, not a causal tool effect.
"""

from __future__ import annotations

import re
import sqlite3
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from atr import adaptive
from atr.delivery_metrics import COUNTERS, noncached
from atr.marginal import _grade, _Step, _trace, _window

Row = dict[str, Any]


def _exists(db: sqlite3.Connection, table: str = "first_turns") -> bool:
    return (
        db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
        is not None
    )


def _recent(db: sqlite3.Connection) -> str:
    # The host can apply a choice on the second call after an identical preview.
    # Follow that actual receipt, never infer a match from a repeated operation.
    # A review without a single attributable first step then contributes a null
    # vote, preventing old wins from surviving a failed or ambiguous delivery.
    priority = ""
    if _exists(db, "receipt_choices"):
        priority = """EXISTS (SELECT 1 FROM receipt_choices c
            WHERE c.thread=y.thread AND c.turn=y.turn
              AND c.choice IN ('prefer_compact','retain')) DESC,"""
    return f"""
    SELECT x.route,substr(x.expected,-64),f.profile,f.vote
    FROM reviews r JOIN runs x ON x.thread=r.candidate
    LEFT JOIN first_turns f ON f.candidate=r.candidate AND f.control=r.control
        AND f.review=r.route AND f.at=r.at AND f.route=x.route
        AND f.contract=substr(x.expected,-64)
    WHERE r.at BETWEEN ? AND ?
      AND (f.reason IS NOT 'verified_preview' OR r.usable IS NOT 1 OR r.passed IS NOT 1)
      AND x.rowid=(SELECT y.rowid FROM runs y WHERE y.thread=r.candidate
                   ORDER BY {priority} y.started,y.rowid LIMIT 1)
      AND x.expected LIKE 'wb3:%:%'
"""


_ORDER = " ORDER BY r.at DESC,r.rowid DESC"


def _choose(votes: list[sqlite3.Row]) -> str:
    if len(votes) >= 2 and votes[0][2:] == votes[1][2:]:
        vote = votes[0][3]
        if vote in ("retain", "prefer_compact"):
            return str(vote)
    return "observe"


def _decision(db: sqlite3.Connection, route: str, contract: str, now: float) -> str:
    votes = db.execute(
        _recent(db) + " AND x.route=? AND substr(x.expected,-64)=?" + _ORDER + " LIMIT 2",
        (now - adaptive.WINDOW, now, route, contract),
    ).fetchall()
    return _choose(votes)


def advice(
    db: sqlite3.Connection,
    thread: str,
    route: str,
    marker: str,
    now: float,
    *,
    preview: str | None = None,
) -> str:
    """Only for the first delivery. Neither the preview nor its cost is dropped."""
    if not re.fullmatch("wb3:[0-9a-f]{64}:[0-9a-f]{64}", marker) or not _exists(db):
        return "observe"
    earlier = db.execute(
        "SELECT route,expected,outcome,closed,started FROM runs WHERE thread=? LIMIT 2",
        (thread,),
    ).fetchall()
    if earlier and (
        len(earlier) != 1
        or not preview
        or preview == marker
        or earlier[0][:4] != (route, preview, "computed", 1)
        or not 0 <= now - earlier[0][4] <= adaptive.LEASE
    ):
        return "observe"
    return _decision(db, route, marker[-64:], now)


def status(db: sqlite3.Connection, now: float) -> Row:
    """Only counts, without per-project keys, input digests or trial identifiers."""
    grouped: dict[tuple[str, str], list[sqlite3.Row]] = defaultdict(list)
    if _exists(db):
        for row in db.execute(_recent(db) + _ORDER, (now - adaptive.WINDOW, now)):
            grouped[row[0], row[1]].append(row)
    known = [v for v in grouped.values() if any(r[3] for r in v)]
    return dict(
        pairs=sum(r[3] is not None for votes in known for r in votes),
        contracts=len(known),
        advice=dict(Counter(_choose(v) for v in known)),
    )


def sample_status(db: sqlite3.Connection, cwd: Path, now: float) -> Row:
    """Only vary detail in explicitly requested sample layouts in this project.

    Choose the latest reviewed split workflow, not the latest *loss*. A missing
    or ambiguous breakdown therefore supersedes earlier positive evidence.
    """
    empty = dict(compact=False, reason="unreviewed")
    if not _exists(db, "sample_costs"):
        return empty
    route = adaptive.route_key(cwd, "workbench", "split", 0)
    row = db.execute(
        """SELECT s.delta,s.cold_delta,s.agent_delta,s.repeated,r.usable,r.passed,
                  s.steps,(SELECT COUNT(*) FROM runs y WHERE y.thread=r.candidate)
           FROM runs x JOIN reviews r ON r.candidate=x.thread
           LEFT JOIN sample_costs s ON s.candidate=r.candidate AND s.control=r.control
             AND s.review=r.route AND s.at=r.at AND s.route=x.route
           WHERE x.route=? AND x.operation='split' AND r.route LIKE 'flow:%'
             AND r.at BETWEEN ? AND ?
           ORDER BY x.started DESC,r.at DESC,r.rowid DESC LIMIT 1""",
        (route, now - adaptive.WINDOW, now),
    ).fetchone()
    if row is None or row[0] is None or row[6] != row[7]:
        return empty
    delta, cold, agent, repeated, usable, passed = row[:6]
    parent = cold - agent
    if not (usable and passed):
        reason = "quality"
    elif delta * cold < 0:
        reason = "cache_reversal"
    elif max(delta, cold) >= 0:
        reason = "no_overrun"
    elif agent < min(0, parent):
        # Children account for more of the cold overrun than the parent.
        reason = "delegation"
    elif repeated:
        reason = "repeated"
    else:
        reason = "unattributed"
    return dict(
        compact=reason in ("delegation", "repeated"),
        reason=reason,
        delta=delta,
        cold_delta=cold,
        agent_delta=agent,
        parent_cold_delta=parent,
        repeated=repeated,
    )


def sample_advice(db: sqlite3.Connection, cwd: Path, now: float) -> bool:
    return sample_status(db, cwd, now)["compact"] is True


def _children(item: Row) -> tuple[int, int]:
    """Reconcile child charges and bound initial cache hits by the parent bill."""
    meter = item["meter"]
    charges = []
    for turn in meter["turns"]:
        child = turn["agent_usage"]
        cost = noncached(child)
        parent = {k: turn["usage"].get(k, 0) - child.get(k, 0) for k in COUNTERS}
        hit = turn["first_request_cached"]
        first = turn["first_request_input"]
        if (
            type(turn["agent_noncached"]) is not int
            or cost != turn["agent_noncached"]
            or type(turn["agent_turns"]) is not int
            or turn["agent_turns"] < 0
            or (not turn["agent_turns"] and any(child.get(k, 0) for k in COUNTERS))
            or (turn["agent_turns"] and child["input_tokens"] <= 0)
            or noncached(parent) + cost != turn["noncached"]
            or type(first) is not int
            or not 0 < first <= parent["input_tokens"]
            or type(hit) is not int
            or not 0 <= hit <= min(first, parent["cached_input_tokens"])
            or first - hit > parent["input_tokens"] - parent["cached_input_tokens"]
        ):
            raise ValueError
        charges.append(cost)
    if type(meter["agent_noncached"]) is not int or sum(charges) != meter["agent_noncached"]:
        raise ValueError
    return charges[0], sum(charges)


def _sample_bill(item: Row) -> bool:
    meter = item["meter"]
    for key in ("delegated_operations", "submit_receipts"):
        if type(item[key]) is not int or item[key] != 0:
            return False
    for key in ("receipts", "atr_mcp", "workbench_calls", "workbench_help"):
        counts = [part[key] for part in (meter, *meter["turns"])]
        if any(type(n) is not int or n < 0 for n in counts) or counts[0] != sum(counts[1:]):
            return False
    return True


def _first(item: Row, cost: int, cold: int) -> tuple[int, int, bool]:
    if _window(item, 1) != (cost, cold) or item.get("delegated_operations"):
        raise ValueError
    turn = item["meter"]["turns"][0]
    for n, grade in enumerate(item["by_turn"], 1):
        checks = [v for k, v in item["checks"].items() if k.startswith(f"{n}.")]
        if (
            not checks
            or grade["passed"] is not all(checks)
            or grade["correct"] != sum(checks)
            or grade["possible"] != len(checks)
        ):
            raise ValueError
    return (
        turn["noncached"],
        turn["noncached"] + turn["first_request_cached"],
        item["by_turn"][0]["passed"],
    )


def _verified_preview(db: sqlite3.Connection, thread: str, steps: list[_Step], auto: Row) -> bool:
    # The host binds the opted-in delivery to a single identical preview before
    # execution. Require the same choice on the completed call and in the grade.
    if len(steps) == 1:
        return False
    choices = []
    if _exists(db, "receipt_choices"):
        choices = [
            row[0]
            for row in db.execute(
                """SELECT c.choice FROM runs r LEFT JOIN receipt_choices c
                   ON c.thread=r.thread AND c.turn=r.turn
                   WHERE r.thread=? ORDER BY r.started,r.rowid""",
                (thread,),
            )
        ]
    reported = [e.get("first_choice") for e in auto["local_operations"]]
    if steps[1].turn != 1:
        if any(choices[1:]) or any(reported[1:]):
            raise ValueError
        return False
    if (
        (len(steps) > 2 and steps[2].turn == 1)
        or steps[0].route != steps[1].route
        or steps[0].operation != steps[1].operation
        or steps[0].contract == steps[1].contract
        or any(s.outcome != "computed" for s in steps)
        or choices != reported
        or choices[1] not in ("retain", "prefer_compact")
        or sum(c is not None for c in choices) != 1
    ):
        raise ValueError
    return True


def _insert(
    db: sqlite3.Connection, off: Row, auto: Row, a: str, b: str, cwd: Path, now: float
) -> Row | None:
    calls = auto["meter"]["workbench_calls"]
    if type(calls) is not int or calls < 0:
        return None
    native, full = _grade(off, False), _grade(auto, True)
    if native[3] != full[3] or db.execute("SELECT 1 FROM runs WHERE thread=?", (a,)).fetchone():
        return None
    steps = _trace(db, b, cwd, auto, "", False, now)
    first = steps[0]
    if first.turn != 1 or calls > len(steps):
        return None
    splits = [
        s for s in steps if s.turn == 1 and s.operation == "split" and s.outcome == "computed"
    ]
    sample = bool(
        splits
        and len(steps) > 1
        and all(s.operation in ("sql.inspect", "sql.check", "split") for s in steps)
    )
    # A launcher-only trace identifies the whole workflow, not its first step.
    if not sample and (
        not calls or first.outcome != "computed" or not first.operation.startswith("delivery.")
    ):
        return None
    review = first.route
    if len(steps) > 1:
        flow = adaptive._combination(db, b, cwd)
        if not flow:
            return None
        review = flow[0]
    match = db.execute(
        """SELECT at FROM reviews WHERE route=? AND control=? AND candidate=?
           AND baseline=? AND usable=? AND cost=? AND passed=? AND at BETWEEN ? AND ?""",
        (review, a, b, native[0], native[1], full[0], full[1], now - adaptive.WINDOW, now),
    ).fetchone()
    if not match:
        return None
    before = _first(off, native[0], native[2])
    after = _first(auto, full[0], full[2])
    delta, cold = before[0] - after[0], before[1] - after[1]
    total, total_cold = native[0] - full[0], native[2] - full[2]
    try:
        left, left_all = _children(off)
        right, right_all = _children(auto)
    except (ValueError, KeyError, TypeError):
        if sample:
            return None
        children = None
    else:
        children = left - right, left_all - right_all
    if sample:
        # No standalone reward, even when only one split ran on the first turn.
        route = adaptive.route_key(cwd, "workbench", "split", 0)
        if children is None or any(s.route != route for s in splits):
            return None
        if not _sample_bill(off) or not _sample_bill(auto) or off["meter"]["workbench_help"]:
            return None
        repeated = len(splits) - len({s.contract for s in splits})
        db.execute(
            """INSERT OR IGNORE INTO sample_costs
               (route,review,control,candidate,at,steps,delta,cold_delta,agent_delta,repeated)
               VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (route, review, a, b, match[0], len(steps), delta, cold, children[0], repeated),
        )
        return None
    preview = _verified_preview(db, b, steps, auto)
    if preview:
        if not (native[1] and full[1]) or auto["meter"].get("workbench_help") or children is None:
            return None
        first = steps[1]
    vote = "observe"
    reason = "comparable"
    if preview:
        # A complete, successful two-call delivery leaves earlier evidence in
        # place. Its bill is real, but it cannot say which call saved tokens.
        reason = "verified_preview"
    elif not (before[2] and after[2] and native[1] and full[1]):
        reason = "quality"
    elif delta * cold <= 0:
        reason = "cache_reversal" if delta * cold < 0 else "tie"
    elif auto["meter"].get("workbench_help"):
        reason = "extra_help"
    elif children is None:
        reason = "unverified_agents"
    elif delta * (delta - children[0]) <= 0 or cold * (cold - children[0]) <= 0:
        reason = "agent_reversal"
    elif delta > 0:
        vote = "retain"
    elif total < min(0, children[1]) and total_cold < min(0, children[1]):
        vote = "prefer_compact"
    else:
        reason = "protect_followup"
    inserted = db.execute(
        """INSERT OR IGNORE INTO first_turns
           (route,contract,review,control,candidate,at,profile,vote,reason,delta,cold_delta)
           VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
        (first.route, first.contract, review, a, b, match[0], full[3], vote, reason, delta, cold),
    ).rowcount
    if not inserted:
        return None
    return dict(
        name=auto["name"],
        trial=auto["trial"],
        operation=first.operation,
        delta=delta,
        cold_delta=cold,
        delivery_delta=total,
        delivery_cold_delta=total_cold,
        reason=reason,
        vote=vote,
        advice=_decision(db, first.route, first.contract, now),
    )


def record(home: Path, rows: dict[str, list[Row]], manifest: list[Row]) -> list[Row]:
    """Bind each distinct native/assisted pair once, independent of any minus arm."""
    if not (home / adaptive.DB).is_file():
        return []
    root = Path.cwd()
    try:
        arms = ("off", "auto")
        index = {(r["name"], r["trial"], k): r for k in arms for r in rows[k]}
        primary = [m for m in manifest if m["mode"] in arms]
        ids = {(m["name"], m["trial"], m["mode"]): adaptive.key(m["id"]) for m in primary}
        paths = {(m["name"], m["trial"], m["mode"]): root / m["dir"] for m in primary}
        if (
            len(index) != sum(len(rows[k]) for k in arms)
            or index.keys() != ids.keys()
            or len(ids) != len(primary)
            or len(set(ids.values())) != len(ids)
            or len(set(paths.values())) != len(paths)
            or any(not p.is_relative_to(root) or p.resolve() != p for p in paths.values())
        ):
            return []
    except (OSError, TypeError, ValueError, KeyError):
        return []
    events = []
    with adaptive.connect(home.resolve(), create=False) as db:
        db.execute("BEGIN IMMEDIATE")
        now = time.time()
        db.execute("""CREATE TABLE IF NOT EXISTS first_turns(
            route TEXT, contract TEXT, review TEXT, control TEXT UNIQUE, candidate TEXT PRIMARY KEY,
            at REAL, profile TEXT, vote TEXT, reason TEXT, delta INTEGER, cold_delta INTEGER)""")
        db.execute("""CREATE TABLE IF NOT EXISTS sample_costs(
            route TEXT, review TEXT, control TEXT UNIQUE, candidate TEXT PRIMARY KEY,
            at REAL, steps INTEGER, delta INTEGER, cold_delta INTEGER,
            agent_delta INTEGER, repeated INTEGER)""")
        db.execute(
            """DELETE FROM sample_costs AS s WHERE NOT EXISTS
          (SELECT 1 FROM reviews r WHERE r.route=s.review AND r.control=s.control
             AND r.candidate=s.candidate AND r.at=s.at AND r.at BETWEEN ? AND ?)""",
            (now - adaptive.WINDOW, now),
        )
        db.execute("DELETE FROM first_turns WHERE at<? OR at>?", (now - adaptive.WINDOW, now))
        for row in rows["auto"]:
            pair = (row["name"], row["trial"])
            a, b = (*pair, "off"), (*pair, "auto")
            try:
                event = _insert(db, index[a], row, ids[a], ids[b], paths[b], now)
                if event:
                    events.append(event)
            except (KeyError, ValueError, TypeError, IndexError, OverflowError):
                continue
        db.execute("""DELETE FROM first_turns WHERE rowid IN (
            SELECT rowid FROM first_turns ORDER BY at DESC,rowid DESC LIMIT -1 OFFSET 2000)""")
    return events
