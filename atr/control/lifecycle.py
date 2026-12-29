from __future__ import annotations

import json
import time
from datetime import datetime, timedelta
from typing import Any

from atr.control.registry import ACTIVE, Registry
from atr.errors import ATRError
from atr.models import Dependency, State


class Lifecycle:
    def __init__(self, registry: Registry) -> None:
        self.registry = registry
        self.store, self.settings = registry.store, registry.settings

    def revalidation_targets(self, roots: list[Dependency], *, include_roots: bool) -> list[Dependency]:
        pinned = json.dumps([[item.tool_id, item.version] for item in roots])
        rows = self.store.rows(
            """WITH RECURSIVE changed(id,version) AS (
                SELECT json_extract(value,'$[0]'),json_extract(value,'$[1]') FROM json_each(?)
            ), affected(id,version) AS (
                SELECT d.parent_id,d.parent_version FROM dependencies d
                  JOIN changed c ON c.id=d.child_id AND c.version=d.child_version
                UNION
                SELECT d.parent_id,d.parent_version FROM dependencies d
                  JOIN affected a ON a.id=d.child_id AND a.version=d.child_version
            ), targets(id,version) AS (
                SELECT id,version FROM affected
                UNION SELECT id,version FROM changed WHERE ?
            )
            SELECT t.id,t.version FROM targets t JOIN active a ON a.id=t.id AND a.version=t.version
                 JOIN tools p ON p.id=t.id AND p.version=t.version
            WHERE p.state IN ('temporary','persistent','quarantined') ORDER BY t.id,t.version""",
            (pinned, include_roots),
        )
        return [Dependency(tool_id=row["id"], version=row["version"]) for row in rows]

    def tick(self) -> list[dict[str, Any]]:
        now = self.registry.clock()
        changes: list[dict[str, Any]] = []
        for row in self.store.rows("SELECT * FROM candidates WHERE state!='deleted' AND expires<=?",
                                   (now.timestamp(),)):
            with self.store.transaction() as db:
                db.execute("UPDATE candidates SET state='deleted' WHERE id=?", (row["id"],))
                db.execute("DELETE FROM search WHERE entity='candidate' AND id=?", (row["id"],))
            changes.append({"candidate_id": row["id"], "state": State.DELETED})
        for row in self.store.rows("SELECT * FROM tools WHERE state!='deleted'"):
            target = self._advance(row, now)
            if target:
                changes.append({"tool_id": row["id"], "version": row["version"], "state": target})
        self._retention()
        self.collect_garbage()
        return changes

    def expire_if_due(self, row: dict[str, Any]) -> State | None:
        """Return a transition only if this caller expired the same active epoch."""
        if row["state"] not in ACTIVE:
            return None
        now = self.registry.clock()
        target = self._expiry(row, now.timestamp())
        return self._transition(row, target, now) if target else None

    def ensure_executable(self, tool_id: str, version: str) -> None:
        """Check a root execution without sweeping unrelated versions or history."""
        row = self.store.one("SELECT * FROM tools WHERE id=? AND version=?", (tool_id, version))
        if not row or row["state"] == State.DELETED:
            raise ATRError("not_found", "tool version is not available")
        if row["state"] in ACTIVE:
            target = self._expiry(row, self.registry.clock().timestamp())
            if target:
                self._transition(row, target, self.registry.clock())
                row = self.store.one("SELECT * FROM tools WHERE id=? AND version=?", (tool_id, version))
        if not row or row["state"] not in ACTIVE or not row["reviewed"]:
            raise ATRError("review_required", "inactive or unreviewed tool requires review")

    def record_completion(self, tool_id: str, version: str) -> None:
        """Called after the service commits the run's eligibility and last_used."""
        row = self.store.one("SELECT * FROM tools WHERE id=? AND version=? "
                             "AND state='temporary' AND reviewed=1", (tool_id, version))
        if row and self._promotable(row):
            self._transition(row, State.PERSISTENT, self.registry.clock())

    def _promotable(self, row: dict[str, Any]) -> bool:
        # Only the current epoch counts. Avoid loading results or program objects.
        usage = self.store.one("""SELECT sum(uses) AS uses, count(*) AS tasks, max(inputs) AS inputs
            FROM (SELECT task,count(*) AS uses,count(DISTINCT input_key) AS inputs
                  FROM runs WHERE tool_id=? AND version=? AND epoch=? AND review_run=0
                  AND eligible=1 GROUP BY task)""", (row["id"], row["version"], row["epoch"]))
        if not usage or not usage["uses"]:
            return False
        return ((usage["uses"] >= self.settings.promotion_uses
                 and usage["tasks"] >= self.settings.promotion_tasks)
                or (self.settings.same_task_uses is not None
                    and usage["inputs"] >= self.settings.same_task_uses))

    def _expiry(self, row: dict[str, Any], timestamp: float) -> State | None:
        if row["state"] == State.TEMPORARY:
            if timestamp >= row["window_start"] + timedelta(days=self.settings.temporary_days).total_seconds():
                return State.ARCHIVED
        elif row["state"] == State.PERSISTENT:
            last = row["last_used"] if row["last_used"] is not None else row["window_start"]
            if timestamp - last >= timedelta(days=self.settings.dormant_days).total_seconds():
                return State.DORMANT
        return None

    def _advance(self, row: dict[str, Any], now: datetime) -> State | None:
        target = self._expiry(row, now.timestamp())
        if row["state"] == State.TEMPORARY and row["reviewed"] and self._promotable(row):
            target = State.PERSISTENT
        elif (row["state"] == State.ARCHIVED and row["archived"] is not None
              and now.timestamp() - row["archived"] >= timedelta(days=self.settings.archive_days).total_seconds()):
            target = State.DELETED
        return self._transition(row, target, now) if target else None

    def _transition(self, row: dict[str, Any], target: State, now: datetime) -> State | None:
        tool_id, version = row["id"], row["version"]
        with self.store.transaction() as db:
            if target == State.DELETED and (
                self.registry.referenced(tool_id, version) or db.execute(
                    "SELECT 1 FROM runs WHERE tool_id=? AND version=? AND finished IS NULL",
                    (tool_id, version)).fetchone()
            ):
                return None
            updated = db.execute("UPDATE tools SET state=?,archived=? WHERE id=? AND version=? "
                                 "AND state=? AND epoch=? AND reviewed=? AND last_used IS ?",
                                 (target, now.timestamp() if target == State.ARCHIVED else row["archived"],
                                  tool_id, version, row["state"], row["epoch"], row["reviewed"],
                                  row["last_used"])).rowcount
            if not updated:
                return None
            if target not in ACTIVE:
                db.execute("DELETE FROM search WHERE entity='tool' AND id=? AND version=?",
                           (tool_id, version))
            if target == State.DELETED:
                db.execute("DELETE FROM active WHERE id=? AND version=?", (tool_id, version))
        kind = {State.PERSISTENT: "tool_promoted", State.ARCHIVED: "tool_archived",
                State.DORMANT: "tool_dormant", State.DELETED: "tool_deleted"}[target]
        self.store.emit(kind, now, tool_id=tool_id, version=version)
        return target

    def _retention(self) -> None:
        now = self.registry.clock().timestamp()
        raw_cutoff = now - timedelta(days=self.settings.raw_log_days).total_seconds()
        aggregate_cutoff = now - timedelta(days=self.settings.aggregate_days).total_seconds()
        with self.store.transaction() as db:
            db.execute("DELETE FROM checkpoint_readers WHERE expires<=?", (time.time(),))
            db.execute("""DELETE FROM checkpoint_heads WHERE task IN (
                       SELECT id FROM task_authority WHERE expires<?)
                       AND NOT EXISTS (SELECT 1 FROM effect_dispatches d
                         JOIN runs r ON r.id=d.root_run WHERE r.task=checkpoint_heads.task
                         AND NOT EXISTS (SELECT 1 FROM effect_resolutions e
                                         WHERE e.root_run=d.root_run))""", (raw_cutoff,))
            db.execute("""DELETE FROM artifacts WHERE created<? AND NOT EXISTS (
                       SELECT 1 FROM checkpoint_refs p JOIN runs r ON r.task=p.task
                       WHERE p.ref=artifacts.ref AND r.id=artifacts.run_id)
                       AND NOT EXISTS (SELECT 1 FROM checkpoint_readers p JOIN runs r ON r.task=p.task
                                       WHERE p.ref=artifacts.ref AND r.id=artifacts.run_id)
                       AND NOT EXISTS (SELECT 1 FROM effect_dispatches d
                         WHERE (d.run_id=artifacts.run_id OR d.root_run=artifacts.run_id)
                         AND NOT EXISTS (SELECT 1 FROM effect_resolutions e
                                         WHERE e.root_run=d.root_run))""", (raw_cutoff,))
            db.execute("DELETE FROM model_candidates WHERE expires<=?", (now,))
            db.execute("DELETE FROM model_operations WHERE task IN "
                       "(SELECT id FROM task_authority WHERE expires<?)", (raw_cutoff,))
            # Preserve non-sensitive counters and refs but expire raw excerpts.
            for row in db.execute("""SELECT id,result FROM runs WHERE finished<? AND NOT EXISTS (
                                  SELECT 1 FROM checkpoint_refs p JOIN artifacts a ON a.ref=p.ref
                                  WHERE p.task=runs.task AND a.run_id=runs.id)
                                  AND NOT EXISTS (SELECT 1 FROM checkpoint_readers p
                                    JOIN artifacts a ON a.ref=p.ref WHERE p.task=runs.task AND a.run_id=runs.id)
                                  AND NOT EXISTS (SELECT 1 FROM effect_dispatches d
                                    WHERE (d.run_id=runs.id OR d.root_run=runs.id)
                                    AND NOT EXISTS (SELECT 1 FROM effect_resolutions e
                                                    WHERE e.root_run=d.root_run))""", (raw_cutoff,)).fetchall():
                result = json.loads(row["result"])
                if result.get("stdout_excerpt") == "" and result.get("artifacts") == []:
                    continue
                result["stdout_excerpt"], result["artifacts"] = "", []
                db.execute("UPDATE runs SET result=? WHERE id=?", (json.dumps(result), row["id"]))
            db.execute("DELETE FROM events WHERE timestamp<?", (aggregate_cutoff,))
            db.execute("""DELETE FROM costs WHERE timestamp<? AND NOT EXISTS (
                SELECT 1 FROM reservations r WHERE r.state!='settled'
                AND costs.id GLOB r.id || ':*')""", (aggregate_cutoff,))

    def collect_garbage(self) -> int:
        # Directory enumeration can be slow and must not reserve the WAL writer.
        cutoff = time.time() - 3600
        candidates = []
        for folder in self.store.objects.iterdir():
            if folder.is_symlink() or folder.is_junction() or not folder.is_dir():
                continue
            for path in folder.iterdir():
                try:
                    if not path.is_symlink() and path.is_file() and path.stat().st_mtime < cutoff:
                        candidates.append(path)
                except FileNotFoundError:
                    continue
        if not candidates:
            return 0

        deleted = 0
        # Cross-client publishers link objects under the same write lock.
        with self.store.transaction() as db:
            refs = {r[0] for r in db.execute(
                "SELECT program_ref FROM tools WHERE state!='deleted' UNION ALL "
                "SELECT program_ref FROM candidates WHERE state!='deleted' UNION ALL "
                "SELECT ref FROM artifacts")}
            for path in candidates:
                ref = "artifact:sha256/" + path.parent.name + path.name
                if ref in refs or path.parent.is_symlink() or path.parent.is_junction():
                    continue
                try:
                    if not path.is_symlink() and path.is_file() and path.stat().st_mtime < cutoff:
                        path.unlink()
                        deleted += 1
                except FileNotFoundError:
                    continue
        return deleted
