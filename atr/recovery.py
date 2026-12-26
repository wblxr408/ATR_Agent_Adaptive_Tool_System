from __future__ import annotations

import sqlite3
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


class ResumeSecuritySnapshot(Contract):
    """Host-issued security conditions required to authorize checkpoint resume (A2AB-11)."""

    policy_digest: str = Field(min_length=1, max_length=256)
    auth_version: int = Field(ge=0)
    release_digests: dict[str, str] = Field(default_factory=dict, max_length=256)
    provenance_refs: list[str] = Field(default_factory=list, max_length=512)
    security_generation: int = Field(ge=0)
    task_deadline: float = Field(gt=0)


class TaskRecovery:
    """Host-only rolling state. Ephemeral handles never touch checkpoint storage."""

    def __init__(self, store: Store, task: str, check: Callable[[], object], *,
                 enabled: bool, budget: int) -> None:
        self.store, self.task, self.check = store, task, check
        self.enabled, self.budget = enabled, budget

    @staticmethod
    def _ensure_security_table(db: sqlite3.Connection) -> None:
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS checkpoint_security (
                task TEXT PRIMARY KEY REFERENCES checkpoint_heads(task) ON DELETE CASCADE,
                revision INTEGER NOT NULL,
                snapshot TEXT NOT NULL
            )
            """
        )

    def _table_exists(self, table_name: str) -> bool:
        return (
            self.store.one(
                "SELECT 1 AS hit FROM sqlite_master WHERE type='table' AND name=?",
                (table_name,),
            )
            is not None
        )

    def read(self) -> Json | None:
        with self.borrow(pin=False) as state:
            return state

    @contextmanager
    def borrow(self, *, pin: bool = True) -> Iterator[Json | None]:
        """Keep a bounded lease on the returned evidence until the reader exits."""
        if not self.enabled:
            yield None
            return
        reader = None
        snapshot = None
        if not pin:
            # Read-only path avoids acquiring a SQLite BEGIN IMMEDIATE write lock.
            self.check()
            row = self.store.one(
                "SELECT revision,event,payload FROM checkpoint_heads WHERE task=?",
                (self.task,),
            )
            if row is not None and row["payload"] is not None:
                state = RecoveryState.model_validate_json(row["payload"])
                snapshot = {
                    "revision": row["revision"],
                    "event": row["event"],
                    "state": state.model_dump(mode="json"),
                }
            yield snapshot
            return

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

    def save(
        self,
        raw: Json,
        *,
        event: SaveEvent,
        expected_revision: int,
        security_snapshot: ResumeSecuritySnapshot | None = None,
    ) -> Json | None:
        if not self.enabled:
            return None
        if event not in ("milestone", "waiting", "handoff", "explicit"):
            raise ATRError("checkpoint_event", "a consequential task event is required")
        state = RecoveryState.model_validate(raw)
        payload = canonical(state)
        security_payload: str | None = None
        if security_snapshot is not None:
            validated_sec = ResumeSecuritySnapshot.model_validate(
                security_snapshot.model_dump(mode="json")
            )
            security_payload = canonical(validated_sec)
        size = len(payload.encode("utf-8")) + (
            len(security_payload.encode("utf-8")) if security_payload is not None else 0
        )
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
            if security_payload is not None:
                self._ensure_security_table(db)
                db.execute(
                    """
                    INSERT INTO checkpoint_security(task, revision, snapshot) VALUES (?,?,?)
                    ON CONFLICT(task) DO UPDATE SET
                        revision=excluded.revision,
                        snapshot=excluded.snapshot
                    """,
                    (self.task, revision, security_payload),
                )
        return {"revision": revision, "event": event, "state": state.model_dump(mode="json")}

    def verify_resume(
        self,
        *,
        current_policy_digest: str,
        current_auth_version: int,
        current_release_digests: dict[str, str],
        quarantined_refs: set[str],
        current_security_generation: int,
        now: float | None = None,
    ) -> tuple[bool, str]:
        """Verify all 4 drift dimensions plus stop and deadline before resuming (A2AB-11).

        Read-only and fail-closed: produces zero business or checkpoint side effects.
        """
        if not self.enabled:
            return False, "checkpoint_disabled"
        try:
            self.check()
        except ATRError as exc:
            if exc.code == "task_expired":
                return False, "resume_expired"
            return False, "resume_authority_changed"

        if self._table_exists("security_state"):
            stopped = self.store.one(
                """
                SELECT 1 AS hit FROM security_state
                WHERE stopped=1 AND (
                    scope_kind='global' OR (scope_kind='root_task' AND scope_id=?)
                )
                LIMIT 1
                """,
                (self.task,),
            )
            if stopped is not None:
                return False, "resume_stopped"

        head = self.store.one(
            "SELECT revision, payload FROM checkpoint_heads WHERE task=?",
            (self.task,),
        )
        if head is None or head["payload"] is None:
            return False, "checkpoint_missing"

        if not self._table_exists("checkpoint_security"):
            return False, "resume_security_missing"

        sec_row = self.store.one(
            "SELECT revision, snapshot FROM checkpoint_security WHERE task=?",
            (self.task,),
        )
        if sec_row is None or int(sec_row["revision"]) != int(head["revision"]):
            return False, "resume_security_missing"

        state = RecoveryState.model_validate_json(head["payload"])
        snapshot = ResumeSecuritySnapshot.model_validate_json(sec_row["snapshot"])

        if current_security_generation != snapshot.security_generation:
            return False, "resume_stopped"

        check_now = time.time() if now is None else now
        if check_now >= snapshot.task_deadline:
            return False, "resume_expired"

        if current_policy_digest != snapshot.policy_digest:
            return False, "resume_policy_changed"

        if current_auth_version != snapshot.auth_version:
            return False, "resume_authority_changed"

        for tool_key, expected_digest in snapshot.release_digests.items():
            if current_release_digests.get(tool_key) != expected_digest:
                return False, "resume_release_changed"
            if self._table_exists("security_state"):
                stopped_rel = self.store.one(
                    """
                    SELECT 1 AS hit FROM security_state
                    WHERE stopped=1 AND scope_kind='release' AND scope_id IN (?, ?)
                    LIMIT 1
                    """,
                    (tool_key, expected_digest),
                )
                if stopped_rel is not None:
                    return False, "resume_stopped"

        for ref in (*snapshot.provenance_refs, *state.artifacts):
            if ref in quarantined_refs:
                return False, "resume_source_quarantined"

        return True, "ok"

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
                if db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='checkpoint_security'"
                ).fetchone():
                    db.execute("DELETE FROM checkpoint_security WHERE task=?", (self.task,))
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
