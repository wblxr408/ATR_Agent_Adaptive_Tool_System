"""Link observable stdio operations to local, host-graded desktop comparisons."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable
from pathlib import Path

from atr import adaptive
from atr.desk_binding import Binding
from atr.models import Json


def dispatch(
    home: Path,
    binding: Binding,
    key: str,
    root: Path,
    operation: str,
    size: int,
    *,
    automatic: bool,
    run: Callable[[dict[str, float] | None], Json],
) -> Json:
    """A policy may suppress automation but cannot authorize an operation.

    Keep a logical call separate from the submit hook for the same turn. A
    successful tool result is only 'computed'. Approval and complete usage
    require the external host review, not MCP arguments or a model assertion.
    """
    route = adaptive.route_key(root, "mcp", operation, size)
    identity = adaptive.key("desk", binding.task.root_task_id, key)
    now = time.time()
    history = None
    recorded = False
    try:
        with adaptive.connect(home) as db:
            db.execute("BEGIN IMMEDIATE")
            adaptive._maintain(db, now)
            policy = adaptive.policy(db, route, now)
            if automatic and policy["state"] == "direct":
                return dict(status="deferred", decision="DIRECT", reason=policy["reason"])
            measured = policy.get("history")
            if measured and all(type(v) in (float, int) for v in measured.values()):
                history = measured
            recorded = bool(
                db.execute(
                    """INSERT OR IGNORE INTO runs(
                    thread,turn,scope,route,operation,started,outcome,expected,incomplete)
                    VALUES(?,?,?,?,?,?,'running','',1)""",
                    (binding.thread, identity, adaptive.key(str(root)), route, operation, now),
                ).rowcount
            )
    except (OSError, sqlite3.Error, ValueError):
        # A disabled/unavailable meter grants no new permissions or approval.
        pass
    outcome = "interrupted"
    try:
        result = run(history)
        outcome = {"succeeded": "computed", "failed": "failed", "deferred": "deferred"}.get(
            result.get("status", ""), "interrupted"
        )
        return result
    finally:
        if recorded:
            try:
                with adaptive.connect(home, create=False) as db:
                    db.execute(
                        """UPDATE runs SET outcome=?,closed=1
                           WHERE thread=? AND turn=? AND closed=0""",
                        (outcome, binding.thread, identity),
                    )
                    if automatic and outcome == "failed":
                        recent = db.execute(
                            """SELECT outcome FROM runs WHERE thread=? AND route=?
                               AND started>? ORDER BY started DESC LIMIT 2""",
                            (binding.thread, route, time.time() - 600),
                        ).fetchall()
                        if len(recent) == 2 and all(r[0] == "failed" for r in recent):
                            adaptive._trip(db, route, time.time(), "repeated_failure")
            except (OSError, sqlite3.Error, ValueError):
                pass
