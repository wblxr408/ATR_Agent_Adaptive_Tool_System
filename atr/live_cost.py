"""Local cost alarms. Unpaired observations are never a grade or a saving."""

from __future__ import annotations

import sqlite3
from contextlib import suppress
from pathlib import Path
from statistics import median

from atr import adaptive


def _exists(db: sqlite3.Connection) -> bool:
    return bool(
        db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='live_scope'"
        ).fetchone()
    )


def bind(db: sqlite3.Connection, thread: str, turn: str) -> None:
    """Attach the current project to one closed receipt, never to old unbound runs."""
    # Optional observations never own the surrounding receipt transaction.
    with suppress(sqlite3.Error, OSError, ValueError):
        db.execute("""CREATE TABLE IF NOT EXISTS live_scope(
            thread TEXT, turn TEXT, started REAL, project TEXT, PRIMARY KEY(thread,turn))""")
        db.execute(
            """INSERT OR IGNORE INTO live_scope(thread,turn,started,project)
            SELECT thread,turn,started,? FROM runs WHERE thread=? AND turn=? AND closed=1""",
            (adaptive._project(Path.cwd()), thread, turn),
        )


def prune(db: sqlite3.Connection) -> None:
    with suppress(sqlite3.Error):
        if _exists(db):
            db.execute("""DELETE FROM live_scope AS s WHERE NOT EXISTS (
                SELECT 1 FROM runs r WHERE r.thread=s.thread AND r.turn=s.turn AND r.started=s.started)""")


_UNPAIRED = """r.thread NOT IN (SELECT control FROM reviews UNION SELECT candidate FROM reviews)"""


def overrun(
    db: sqlite3.Connection, route: str, now: float, unit_cost: float, current: tuple[str, str]
) -> bool:
    """Two adjacent independent observations. A missing bill breaks the streak."""
    runs = db.execute(
        f"""SELECT r.* FROM runs r WHERE r.route=? AND r.closed=1
        AND r.started BETWEEN ? AND ? AND {_UNPAIRED}
        ORDER BY r.started DESC,r.rowid DESC LIMIT 2""",
        (route, now - adaptive.LEASE, now),
    ).fetchall()
    if len({r["thread"] for r in runs}) != 2 or current not in {
        (r["thread"], r["turn"]) for r in runs
    }:
        return False
    controls = db.execute(
        """SELECT baseline,usable FROM reviews WHERE route=?
        AND at BETWEEN ? AND ? ORDER BY at DESC,rowid DESC LIMIT 8""",
        (route, now - adaptive.WINDOW, now),
    )
    successful = [r["baseline"] for r in controls if r["usable"] and r["baseline"] > 0]
    if len(successful) >= 3:
        unit_cost = min(unit_cost, median(successful))
    return all(
        r["outcome"] == "adopted"
        and not r["incomplete"]
        and r["attempts"] > 0
        and r["tokens"] > unit_cost
        for r in runs
    )


def summary(db: sqlite3.Connection, now: float) -> dict[str, int]:
    """No projection when bindings are missing or invalid. Never infer a zero bill."""
    try:
        return _summary(db, now) if _exists(db) else {}
    except (sqlite3.Error, OSError, TypeError, ValueError, AttributeError):
        return {}


def _summary(db: sqlite3.Connection, now: float) -> dict[str, int]:
    result = dict(
        workbench_runs=0,
        workbench_failures=0,
        same_input_repeats=0,
        failure_retries=0,
        adopted_turns=0,
        billed_turns=0,
        incomplete_turns=0,
        observed_tokens=0,
        extra_requests=0,
        cost_alarms=0,
    )
    rows = db.execute(
        f"""SELECT r.*, c.reason FROM live_scope s
        JOIN runs r USING(thread,turn,started)
        LEFT JOIN circuits c ON c.route=r.route AND c.until>?
        WHERE s.project=? AND r.closed=1 AND r.started BETWEEN ? AND ? AND {_UNPAIRED}
        ORDER BY r.started DESC,r.rowid DESC LIMIT 6000""",
        (now, adaptive._project(Path.cwd()), now - adaptive.WINDOW, now),
    ).fetchall()
    seen: set[tuple[str, str, str]] = set()
    alarms: set[str] = set()
    for r in rows:
        if r["reason"] == "observed_overrun":
            alarms.add(r["route"])
        if r["outcome"] in ("computed", "failed"):
            # The workbench has no model bill. Never attribute chat costs to it.
            result["workbench_runs"] += 1
            result["workbench_failures"] += int(r["outcome"] == "failed")
            if r["expected"].startswith("wb3:"):
                contract = (r["thread"], r["route"], r["expected"])
                if contract in seen:
                    result["same_input_repeats"] += 1
                    result["failure_retries"] += int(r["outcome"] == "failed")
                seen.add(contract)
        elif r["incomplete"] or r["attempts"] <= 0 or r["tokens"] <= 0:
            result["incomplete_turns"] += 1
        else:
            result["billed_turns"] += 1
            result["observed_tokens"] += r["tokens"]
            result["extra_requests"] += r["attempts"] - 1
            result["adopted_turns"] += int(r["outcome"] == "adopted")
    result["cost_alarms"] = len(alarms)
    return result
