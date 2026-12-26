from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Literal
from uuid import uuid4

from pydantic import Field

from atr.errors import ATRError
from atr.models import Contract, Json, canonical
from atr.storage import Store

SaveEvent = Literal["milestone", "waiting", "handoff", "explicit"]


class RecoveryState(Contract):
    task_revision: int = Field(ge=1)
    next_node: str = Field(min_length=1, max_length=128)
    completed: dict[str, str] = Field(default_factory=dict, max_length=256)
    versions: dict[str, str] = Field(default_factory=dict, max_length=256)
    artifacts: list[str] = Field(default_factory=list, max_length=128)


class TaskRecovery:
    """Host-only rolling state. Ephemeral handles never touch checkpoint storage."""

    def __init__(self, store: Store, task: str, check: Callable[[], object], *,
                 enabled: bool, budget: int) -> None:
        self.store, self.task, self.check = store, task, check
        self.enabled, self.budget = enabled, budget

    def read(self) -> Json | None:
        with self.borrow() as state:
            return state

    @contextmanager
    def borrow(self) -> Iterator[Json | None]:
        """Keep a bounded lease on the returned evidence until the reader exits."""
        if not self.enabled:
            yield None
            return
        reader = None
        snapshot = None
        with self.store.transaction() as db:
            self.check()
            row = db.execute("SELECT revision,event,payload FROM checkpoint_heads WHERE task=?",
                             (self.task,)).fetchone()
            if row is not None and row["payload"] is not None:
                state = RecoveryState.model_validate_json(row["payload"])
                snapshot = {"revision": row["revision"], "event": row["event"],
                            "state": state.model_dump(mode="json")}
                if state.artifacts:
                    reader = uuid4().hex
                    expiry = time.time() + 900
                    db.executemany("INSERT INTO checkpoint_readers VALUES (?,?,?,?)",
                                   [(reader, self.task, ref, expiry) for ref in set(state.artifacts)])
        try:
            yield snapshot
        finally:
            if reader:
                with self.store.transaction() as db:
                    db.execute("DELETE FROM checkpoint_readers WHERE reader=?", (reader,))

    def save(self, raw: Json, *, event: SaveEvent, expected_revision: int) -> Json | None:
        if not self.enabled:
            return None
        if event not in ("milestone", "waiting", "handoff", "explicit"):
            raise ATRError("checkpoint_event", "a consequential task event is required")
        state = RecoveryState.model_validate(raw)
        payload = canonical(state)
        size = len(payload.encode("utf-8"))
        if size > min(self.budget, 262_144):
            raise ATRError("checkpoint_budget", "checkpoint is too large")
        with self.store.transaction() as db:
            self.check()
            prior = db.execute("SELECT revision,payload FROM checkpoint_heads WHERE task=?",
                               (self.task,)).fetchone()
            if expected_revision != (prior["revision"] if prior else 0):
                raise ATRError("checkpoint_revision", "expected checkpoint revision is stale")
            if prior and prior["payload"] is None:
                raise ATRError("checkpoint_finished", "completed checkpoint cannot be reopened")
            if prior and RecoveryState.model_validate_json(prior["payload"]).task_revision > state.task_revision:
                raise ATRError("checkpoint_revision", "task revision cannot move backward")
            used = db.execute(
                "SELECT COALESCE(SUM(length(CAST(payload AS BLOB))),0) FROM checkpoint_heads WHERE task<>?",
                (self.task,),
            ).fetchone()[0]
            for ref in set(state.artifacts):
                if not db.execute(
                    "SELECT 1 FROM artifacts a JOIN runs r ON r.id=a.run_id WHERE a.ref=? AND r.task=?",
                    (ref, self.task),
                ).fetchone():
                    raise ATRError("checkpoint_artifact", "checkpoint artifact is outside the task")
            refs = {row["ref"] for row in db.execute(
                "SELECT ref FROM checkpoint_refs WHERE task<>? "
                "UNION SELECT ref FROM checkpoint_readers WHERE expires>?", (self.task, time.time()),
            )}
            refs.update(state.artifacts)
            evidence_bytes = sum(self.store.object_path(ref).stat().st_size for ref in refs)
            if used + size + evidence_bytes > self.budget:
                raise ATRError("checkpoint_budget", "checkpoint domain has no reclaimable budget")
            revision = expected_revision + 1
            db.execute("""INSERT INTO checkpoint_heads VALUES (?,?,?,?)
                          ON CONFLICT(task) DO UPDATE SET revision=excluded.revision,
                          event=excluded.event, payload=excluded.payload""",
                       (self.task, revision, event, payload))
            db.execute("DELETE FROM checkpoint_refs WHERE task=?", (self.task,))
            db.executemany("INSERT INTO checkpoint_refs VALUES (?,?)",
                           [(self.task, ref) for ref in sorted(set(state.artifacts))])
        return {"revision": revision, "event": event, "state": state.model_dump(mode="json")}

    def finish(self, *, expected_revision: int) -> bool:
        if not self.enabled:
            return False
        with self.store.transaction() as db:
            self.check()
            updated = db.execute(
                """UPDATE checkpoint_heads SET revision=revision+1,payload=NULL
                   WHERE task=? AND revision=? AND payload IS NOT NULL""",
                (self.task, expected_revision),
            ).rowcount
            if updated:
                db.execute("DELETE FROM checkpoint_refs WHERE task=?", (self.task,))
        return bool(updated)

    def physical_bytes(self) -> int:
        if not self.enabled:
            return 0
        self.check()
        size = 0
        for suffix in ("", "-wal", "-shm"):
            try:
                size += (self.store.home / ("registry.sqlite3" + suffix)).stat().st_size
            except FileNotFoundError:
                continue
        with self.store.transaction() as db:
            for row in db.execute("""SELECT ref FROM checkpoint_refs
                                   UNION SELECT ref FROM checkpoint_readers WHERE expires>?""",
                                  (time.time(),)):
                size += self.store.object_path(row["ref"]).stat().st_size
        return size
