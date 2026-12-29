"""Host-owned task leases for the single-user stdio desk.

Codex's per-call metadata is a correlation key, never a task credential or a
file grant. No metadata means process-local continuity only. Each root shares a
fixed budget across descendants. Thread-local operation and result names keep
siblings from reading each other's results. A2ABreak v2.0 03, 06, 08, 10, 11.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from atr.control.authority import TaskContext
from atr.errors import ATRError
from atr.models import canonical
from atr.native import NativeSession, admission_lock
from atr.policy import is_link
from atr.storage import digest


def _identifier(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:-]{0,127}", value):
        raise ATRError("invalid_metadata", "Malformed host correlation key")
    return value


@dataclass(frozen=True)
class Binding:
    task: TaskContext
    thread: str
    turn: str

    def operation_key(self, explicit: str, request: list[Any]) -> str:
        if len(explicit) > 200:
            raise ATRError("invalid_grant", "Business key is too long")
        key = ["business", explicit] if explicit else ["request", self.turn, request]
        return self.thread + ":" + digest(canonical(key))


class DeskBindings:
    def __init__(self, session: NativeSession, workspace: Path | None) -> None:
        self.session = session
        self.project = digest(os.path.normcase(str((workspace or Path.cwd()).resolve())))
        self.root = session.home / "desk-leases"
        with session.runtime.store.transaction() as db:
            db.execute("CREATE TABLE IF NOT EXISTS desk_roots(scope TEXT PRIMARY KEY,task TEXT)")
            db.execute(
                "CREATE TABLE IF NOT EXISTS desk_turns("
                "scope TEXT,turn TEXT,task TEXT,PRIMARY KEY(scope,turn))"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS desk_operations("
                "task TEXT,operation TEXT,request TEXT,PRIMARY KEY(task,operation))"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS desk_requests("
                "task TEXT,project TEXT,thread TEXT,turn TEXT,interrupted INTEGER DEFAULT 0,"
                "PRIMARY KEY(task,thread,turn))"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS desk_operation_turns("
                "task TEXT,operation TEXT,thread TEXT,turn TEXT,PRIMARY KEY(task,operation))"
            )

    def bind(self, metadata: Mapping[str, Any] | None) -> Binding:
        meta = metadata or {}
        if self.session.client != "codex" or not ({"threadId", "sessionId"} & meta.keys()):
            task = self.session.context
            return Binding(task, digest(task.root_task_id), "")
        thread = _identifier(meta.get("threadId"))
        root = _identifier(meta.get("sessionId"))
        attrs = meta.get("x-codex-turn-metadata", {})
        if isinstance(attrs, str) and len(attrs) <= 65536:
            attrs = json.loads(attrs)
        if not isinstance(attrs, dict):
            raise ATRError("invalid_metadata", "Malformed Codex turn metadata")
        turn = digest(_identifier(attrs["turn_id"])) if "turn_id" in attrs else ""
        scope = digest(
            canonical([self.session.client, self.session.project_key, self.project, root])
        )
        with admission_lock(self.session.home):
            task = self._lease(scope, turn, thread == root)
        binding = Binding(task, digest(thread), turn)
        if turn:
            with self.session.runtime.store.transaction() as db:
                db.execute(
                    "INSERT OR IGNORE INTO desk_requests(task,project,thread,turn) VALUES (?,?,?,?)",
                    (task.root_task_id, self.project, binding.thread, turn),
                )
        return binding

    def check(self, binding: Binding) -> None:
        if binding.turn and self.session.runtime.store.one(
            "SELECT 1 FROM desk_requests WHERE task=? AND thread=? AND turn=? AND interrupted=1",
            (binding.task.root_task_id, binding.thread, binding.turn),
        ):
            raise ATRError("cancelled", "Codex interrupted this turn")

    def _lease(self, scope: str, turn: str, root_request: bool) -> TaskContext:
        """Reuse an authenticated task, never extend it or reset consumption on reconnect."""
        runtime = self.session.runtime
        active = runtime.store.one(
            "SELECT a.id,a.expires,a.revoked FROM desk_roots d JOIN task_authority a"
            " ON a.id=d.task WHERE d.scope=?",
            (scope,),
        )
        prior = runtime.store.one(
            "SELECT task FROM desk_turns WHERE scope=? AND turn=?", (scope, turn)
        )
        self.root.mkdir(mode=0o700, exist_ok=True)
        if is_link(self.root) or self.root.resolve() != self.root:
            raise ATRError("unsafe_layout", "Invalid control path")
        if prior and (not active or prior["task"] != active["id"]):
            raise ATRError("task_expired", "This turn belongs to an earlier task")
        if active and active["revoked"]:
            raise ATRError("task_expired", "Host revoked this task")
        if active:
            runtime.kill_switch.assert_active(root_task_id=active["id"])
        expired = active and runtime.clock().timestamp() >= active["expires"]
        if expired and (not root_request or not turn or prior):
            raise ATRError("task_expired", "Only a fresh host root turn can start a new task")
        if not active or expired:
            task = runtime.control.issue_task(max_calls=512, ttl_seconds=28800, max_creations=0)
            # This is the existing host-only context format. No plaintext secrets
            # in the database, event payload, tool result or project directory.
            try:
                runtime.control.save_context(task, self.root / task.root_task_id)
                with runtime.store.transaction() as db:
                    db.execute(
                        "INSERT OR REPLACE INTO desk_roots VALUES (?,?)", (scope, task.root_task_id)
                    )
            except BaseException:
                runtime.control.revoke_task(task)
                raise
            if active:
                (self.root / active["id"]).unlink(missing_ok=True)
        else:
            file = self.root / active["id"]
            if is_link(file) or file.stat().st_nlink != 1:
                raise ATRError("unsafe_layout", "Invalid task credential path")
            task = TaskContext(**json.loads(file.read_text(encoding="utf-8")))
            runtime.control.authenticate(task, active["id"])
        if turn and not prior:
            with runtime.store.transaction() as db:
                db.execute(
                    "INSERT INTO desk_turns VALUES (?,?,?)", (scope, turn, task.root_task_id)
                )
        return task

    def reserve(self, binding: Binding, key: str, request: list[Any], *, local: bool) -> None:
        """One business namespace. Runtime._accept charges inline operations itself."""
        runtime = self.session.runtime
        task = binding.task
        signature = digest(canonical([local, request]))
        with runtime.store.transaction() as db:
            self.check(binding)
            prev = db.execute(
                "SELECT request FROM desk_operations WHERE task=? AND operation=?",
                (task.root_task_id, key),
            ).fetchone()
            if prev:
                if prev["request"] != signature:
                    raise ATRError("operation_conflict", "Operation changed")
                return
            if local:
                runtime.control._consume_call(db, task)
            else:
                authority = runtime.control.authenticate(task)
                if authority["calls"] >= authority["max_calls"]:
                    raise ATRError("task_calls", "No calls remaining on this root")
            db.execute(
                "INSERT INTO desk_operations VALUES (?,?,?)", (task.root_task_id, key, signature)
            )
            if binding.turn:
                db.execute(
                    "INSERT INTO desk_operation_turns VALUES (?,?,?,?)",
                    (task.root_task_id, key, binding.thread, binding.turn),
                )
