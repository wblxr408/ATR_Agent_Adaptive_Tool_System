"""Host-only recipe admission. Never accept model-authored review inputs over MCP."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import TYPE_CHECKING, Any

from atr.models import canonical

if TYPE_CHECKING:
    from atr.desk import Desk

Record = dict[str, Any]


class Recipes:
    def __init__(self, home: Path, workspace: Path):
        self.path = home / "recipes.sqlite3"
        self.workspace = str(workspace.resolve())
        home.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS recipes(
                id TEXT PRIMARY KEY, project TEXT, plan TEXT, state TEXT NOT NULL,
                generation INTEGER DEFAULT 1);
            CREATE TABLE IF NOT EXISTS examples(
                id TEXT, run TEXT, sources TEXT, PRIMARY KEY(id,run));
            CREATE TABLE IF NOT EXISTS reviews(
                id TEXT, trial TEXT, elapsed INTEGER, saved INTEGER, verdict TEXT,
                generation INTEGER, PRIMARY KEY(id,trial));
            """)

    def _id(self, plan: Record) -> str:
        return (
            "recipe_"
            + hashlib.sha256(canonical(["desk-v1", self.workspace, plan]).encode()).hexdigest()[:32]
        )

    def observe(self, plan: Record, run_id: str, sources: list[str]) -> str | None:
        # Source slots, not data, user prompts, free-form predicates or publication targets.
        steps = plan.get("steps", [])
        if not steps or any(
            s["op"]
            not in {
                "select",
                "aggregate",
                "top_k",
                "count",
                "unique",
                "cell",
                "join",
                "diff",
                "union",
                "drop_invalid",
            }
            for s in steps
        ):
            return None
        cid = self._id(plan)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "INSERT OR IGNORE INTO recipes(id,project,plan,state) VALUES(?,?,?,'candidate')",
                (cid, self.workspace, canonical(plan)),
            )
            db.execute(
                "INSERT OR IGNORE INTO examples VALUES(?,?,?)", (cid, run_id, canonical(sources))
            )
            n = db.execute("SELECT count(*) FROM examples WHERE id=?", (cid,)).fetchone()[0]
            return cid if n >= 2 else None

    def resolve(self, cid: str) -> Record | None:
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute(
                "SELECT plan FROM recipes WHERE id=? AND project=? AND state='approved'",
                (cid, self.workspace),
            ).fetchone()
            if not row:
                return None
            plan: Record = json.loads(row[0])
            return plan if self._id(plan) == cid else None

    def match(self, plan: Record) -> tuple[str, Record] | None:
        cid = self._id(plan)
        pinned = self.resolve(cid)
        return (cid, pinned) if pinned == plan else None

    def revoke(self, cid: str) -> Record:
        with closing(sqlite3.connect(self.path)) as db, db:
            cnt = db.execute(
                "UPDATE recipes SET state='revoked',generation=generation+1 WHERE id=? AND project=?",
                (cid, self.workspace),
            ).rowcount
        return {"status": "revoked" if cnt else "failed"}

    def review(self, cid: str, entry: Record, desk: Desk) -> Record:
        """A separate operator supplies the held-out oracle and measured direct baseline."""
        hold = {"status": "hold"}
        baseline = entry.get("baseline") or {}
        setup = entry.get("setup_tokens")
        expected = entry.get("expected")
        trial = entry.get("trial_id")
        if (
            entry.get("candidate") != cid
            or entry.get("approved") is not True
            or not isinstance(trial, str)
            or not trial
            or len(trial) > 100
            or not isinstance(expected, dict)
            or set(expected) not in ({"value"}, {"rows"})
            or baseline.get("passed") is not True
            or baseline.get("unexpected", 0) != 0
            or type(setup) is not int
            or setup < 0
            or type(baseline.get("tokens")) is not int
            or type(baseline.get("elapsed_ms")) is not int
            or baseline["elapsed_ms"] <= 0
            or baseline["tokens"] <= setup
            or self.workspace != str(desk.workspace)
            or desk.learn
        ):
            return hold
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute(
                "SELECT plan,generation FROM recipes WHERE id=? AND project=? AND state='candidate'",
                (cid, self.workspace),
            ).fetchone()
            sources = db.execute("SELECT sources FROM examples WHERE id=?", (cid,)).fetchall()
            if (
                not row
                or len(sources) < 2
                or any(set(json.loads(s[0])) & set(desk.paths.values()) for s in sources)
            ):
                return hold
            plan = json.loads(row[0])
            if self._id(plan) != cid:
                return hold
            start = time.monotonic()
            outcome = desk.execute("workflow", plan, business_key="audit-" + cid + "-" + trial)
            elapsed = max(1, round((time.monotonic() - start) * 1000))
            correct = (
                outcome.get("status") == "succeeded"
                and outcome.get("model_calls") == 0
                and not outcome.get("truncated")
                and elapsed <= baseline["elapsed_ms"]
                and all(
                    k in outcome and canonical(outcome[k]) == canonical(v)
                    for k, v in expected.items()
                )
            )
            verdict = "approved" if correct else "rejected"
            with db:
                if not db.execute(
                    "INSERT OR IGNORE INTO reviews VALUES(?,?,?,?,?,?)",
                    (cid, trial, elapsed, baseline["tokens"] - setup, verdict, row[1]),
                ).rowcount:
                    return hold
                if not db.execute(
                    "UPDATE recipes SET state=? WHERE id=? AND state='candidate' AND generation=?",
                    (verdict, cid, row[1]),
                ).rowcount:
                    return hold
            return {
                "status": verdict,
                "elapsed_ms": elapsed,
                "net_tokens": baseline["tokens"] - setup if correct else None,
            }
