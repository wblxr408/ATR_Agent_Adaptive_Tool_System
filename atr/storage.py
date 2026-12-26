"""Transactional metadata and immutable, content-addressed managed objects."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import tempfile
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from atr.errors import ATRError
from atr.models import Artifact, Event, Program, canonical


def digest(value: bytes | str) -> str:
    return hashlib.sha256(value.encode() if isinstance(value, str) else value).hexdigest()


def program_signature(program_json: str) -> str:
    """Compute the registry identity from a serialized, canonical program."""
    data = json.loads(program_json)
    manifest = data["manifest"]
    for key in ("id", "version", "description", "aliases", "tags", "checks"):
        manifest.pop(key, None)
    return digest(canonical({"manifest": manifest, "files": data.get("files", {}),
                             "binary_files": data.get("binary_files", {})}))


class Redactor:
    def __init__(self, secrets: list[str] | None = None) -> None:
        self.secrets = [s for s in (secrets or []) if s]

    def text(self, value: str) -> str:
        for secret in sorted(self.secrets, key=len, reverse=True):
            value = value.replace(secret, "[REDACTED]")
        value = re.sub(r"(?i)(bearer\s+)[A-Za-z0-9_./+=-]+", r"\1[REDACTED]", value)
        return re.sub(r'''(?i)((?:api[_-]?key|password|secret|token)["']?\s*[:=]\s*["']?)[^\s,"'\}\]]+''',
                      r"\1[REDACTED]", value)

    def data(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, dict):
            result: dict[str, Any] = {}
            for key, child in value.items():
                name = self.text(str(key))
                unique, suffix = name, 1
                while unique in result:
                    suffix += 1
                    unique = f"{name}#{suffix}"
                result[unique] = ("[REDACTED]" if child is not None and re.search(
                    r"(?i)(password|api[_-]?key|secret|authorization|access_token)", str(key))
                    else self.data(child))
            return result
        if isinstance(value, list):
            return [self.data(x) for x in value]
        return value


class Store:
    def __init__(self, home: Path, redactor: Redactor) -> None:
        self.home = home.resolve()
        self.home.mkdir(parents=True, exist_ok=True)
        self.objects = self.home / "objects"
        self.objects.mkdir(exist_ok=True)
        self.redactor = redactor
        self._skill_pin_token: str = uuid4().hex
        self.lock = threading.RLock()
        self.db = sqlite3.connect(self.home / "registry.sqlite3", timeout=30,
                                  check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA busy_timeout=30000")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("PRAGMA temp_store=MEMORY")
        self.db.execute("PRAGMA cache_size=-16000")
        try:
            with self.transaction() as db:
                self._initialize(db)
        except BaseException:
            self.db.close()
            raise

    def _initialize(self, db: sqlite3.Connection) -> None:
        # Read the version under the writer lock, including concurrent first opens.
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version not in (0, 1, 2, 3, 4, 5):
            raise ATRError("schema_version", "unsupported metadata schema version")
        if version == 1:
            db.execute("ALTER TABLE runs ADD COLUMN dynamic INTEGER NOT NULL DEFAULT 0")
        # executescript implicitly commits a pending transaction. This static DDL
        # has no embedded semicolons or triggers, so execute each statement directly.
        schema = """
        CREATE TABLE IF NOT EXISTS host_skill_versions (
          id TEXT NOT NULL, version TEXT NOT NULL, content TEXT NOT NULL,
          PRIMARY KEY(id,version));
        CREATE TABLE IF NOT EXISTS tools (
          id TEXT NOT NULL, version TEXT NOT NULL, program_ref TEXT NOT NULL,
          manifest TEXT NOT NULL, state TEXT NOT NULL, reviewed INTEGER NOT NULL DEFAULT 0,
          review TEXT, created REAL NOT NULL, window_start REAL NOT NULL, archived REAL,
          last_used REAL, epoch INTEGER NOT NULL DEFAULT 0, signature TEXT,
          PRIMARY KEY(id,version));
        CREATE TABLE IF NOT EXISTS active (id TEXT PRIMARY KEY, version TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS candidates (
          id TEXT PRIMARY KEY, program_ref TEXT NOT NULL, signature TEXT NOT NULL,
          manifest TEXT NOT NULL, created REAL NOT NULL, expires REAL NOT NULL,
          root_task_id TEXT NOT NULL, run_id TEXT NOT NULL, state TEXT NOT NULL,
          UNIQUE(signature));
        CREATE TABLE IF NOT EXISTS dependencies (
          parent_id TEXT NOT NULL, parent_version TEXT NOT NULL,
          child_id TEXT NOT NULL, child_version TEXT NOT NULL,
          PRIMARY KEY(parent_id,parent_version,child_id,child_version));
        CREATE TABLE IF NOT EXISTS revalidations (
          task TEXT NOT NULL, change_id TEXT NOT NULL, request TEXT NOT NULL,
          result TEXT, details TEXT,
          PRIMARY KEY(task,change_id));
        CREATE TABLE IF NOT EXISTS staged_releases (
          task TEXT NOT NULL, staging TEXT NOT NULL, audit TEXT NOT NULL UNIQUE,
          request TEXT NOT NULL, result TEXT NOT NULL,
          PRIMARY KEY(task,staging));
        CREATE TABLE IF NOT EXISTS rollout_policies (
          task TEXT NOT NULL, ref TEXT NOT NULL, minimum INTEGER NOT NULL, frozen REAL NOT NULL,
          PRIMARY KEY(task,ref));
        CREATE TABLE IF NOT EXISTS rollout_decisions (
          task TEXT NOT NULL, review TEXT NOT NULL, tool TEXT NOT NULL, family TEXT NOT NULL,
          package TEXT NOT NULL, binding TEXT NOT NULL, result TEXT NOT NULL,
          pending_rollback INTEGER NOT NULL,
          PRIMARY KEY(task,review));
        CREATE TABLE IF NOT EXISTS rollout_revoked_packages (
          package TEXT PRIMARY KEY, decision TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS packaged_client_runs (
          run TEXT PRIMARY KEY, package TEXT NOT NULL, client TEXT NOT NULL,
          task TEXT NOT NULL);
        CREATE VIRTUAL TABLE IF NOT EXISTS search USING fts5(
          entity UNINDEXED, id UNINDEXED, version UNINDEXED, body,
          tokenize='unicode61');
        CREATE TABLE IF NOT EXISTS runs (
          id TEXT PRIMARY KEY, task TEXT NOT NULL, operation TEXT, payload TEXT NOT NULL,
          tool_id TEXT, version TEXT, epoch INTEGER NOT NULL DEFAULT 0,
          parent TEXT, input_key TEXT NOT NULL, retry_of TEXT, cache_hit INTEGER NOT NULL,
          review_run INTEGER NOT NULL DEFAULT 0, started REAL NOT NULL, finished REAL,
          result TEXT NOT NULL, eligible INTEGER NOT NULL DEFAULT 0,
          cancel_requested INTEGER NOT NULL DEFAULT 0,
          dynamic INTEGER NOT NULL DEFAULT 0,
          UNIQUE(task, operation));
        CREATE INDEX IF NOT EXISTS runs_tool ON runs(tool_id, version, epoch);
        CREATE TABLE IF NOT EXISTS artifacts (
          ref TEXT NOT NULL, run_id TEXT NOT NULL, name TEXT NOT NULL, mime TEXT NOT NULL,
          size INTEGER NOT NULL, created REAL NOT NULL, PRIMARY KEY(ref,run_id,name));
        CREATE TABLE IF NOT EXISTS events (
          id TEXT PRIMARY KEY, kind TEXT NOT NULL, task TEXT, run_id TEXT,
          timestamp REAL NOT NULL, data TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS costs (
          id TEXT PRIMARY KEY, task TEXT NOT NULL, run_id TEXT, timestamp REAL NOT NULL,
          category TEXT NOT NULL, currency TEXT NOT NULL, amount REAL,
          data TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS switches (name TEXT PRIMARY KEY, value INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS tasks (id TEXT PRIMARY KEY, started REAL NOT NULL);
        INSERT OR IGNORE INTO switches VALUES ('auto_create',1), ('dynamic_execute',1);
        CREATE TABLE IF NOT EXISTS task_budget (
          task TEXT PRIMARY KEY, reserved REAL NOT NULL DEFAULT 0,
          creations INTEGER NOT NULL DEFAULT 0, repairs INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS reservations (
          id TEXT PRIMARY KEY, task TEXT NOT NULL, maximum REAL NOT NULL,
          run_id TEXT, state TEXT NOT NULL DEFAULT 'pending');
        CREATE TABLE IF NOT EXISTS project_locks (project TEXT PRIMARY KEY, run_id TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS task_authority (
          id TEXT PRIMARY KEY, credential TEXT NOT NULL, scope TEXT NOT NULL,
          expires REAL NOT NULL, max_calls INTEGER NOT NULL, calls INTEGER NOT NULL DEFAULT 0,
          cost_limit REAL NOT NULL, max_creations INTEGER NOT NULL, revoked INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS operation_authority (
          id TEXT PRIMARY KEY, task TEXT NOT NULL, business_key TEXT NOT NULL,
          payload TEXT NOT NULL, rule TEXT NOT NULL, revoked INTEGER NOT NULL DEFAULT 0,
          UNIQUE(task,business_key));
        CREATE TABLE IF NOT EXISTS trusted_acceptance (
          program TEXT PRIMARY KEY, cases TEXT NOT NULL, revoked INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS control_budget (id INTEGER PRIMARY KEY CHECK(id=1), maximum REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS budget_charges (
          id TEXT PRIMARY KEY, task TEXT NOT NULL, amount REAL NOT NULL, identity TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS adapter_uses (
          root_run TEXT NOT NULL, grant_index INTEGER NOT NULL, uses INTEGER NOT NULL,
          PRIMARY KEY(root_run,grant_index));
        CREATE TABLE IF NOT EXISTS effect_dispatches (
          run_id TEXT PRIMARY KEY, root_run TEXT NOT NULL, target TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS effect_resolutions (
          root_run TEXT PRIMARY KEY, target TEXT NOT NULL, receipt TEXT NOT NULL,
          effects INTEGER NOT NULL CHECK(effects IN (0,1)));
        CREATE TABLE IF NOT EXISTS checkpoint_heads (
          task TEXT PRIMARY KEY, revision INTEGER NOT NULL, event TEXT NOT NULL, payload TEXT);
        CREATE TABLE IF NOT EXISTS checkpoint_refs (
          task TEXT NOT NULL REFERENCES checkpoint_heads(task) ON DELETE CASCADE,
          ref TEXT NOT NULL, PRIMARY KEY(task, ref));
        CREATE TABLE IF NOT EXISTS checkpoint_readers (
          reader TEXT NOT NULL, task TEXT NOT NULL, ref TEXT NOT NULL, expires REAL NOT NULL,
          PRIMARY KEY(reader, ref));
        CREATE INDEX IF NOT EXISTS checkpoint_readers_by_ref ON checkpoint_readers(ref);
        CREATE TABLE IF NOT EXISTS route_results (operation TEXT PRIMARY KEY, result TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS model_operations (
          task TEXT NOT NULL, business_key TEXT NOT NULL, request TEXT NOT NULL, result TEXT,
          PRIMARY KEY(task,business_key));
        CREATE TABLE IF NOT EXISTS model_candidates (
          id TEXT PRIMARY KEY, task TEXT NOT NULL, program TEXT NOT NULL, expires REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS evolution_contracts (
          project TEXT NOT NULL, tool TEXT NOT NULL, revision TEXT NOT NULL,
          PRIMARY KEY(project,tool));
        CREATE TABLE IF NOT EXISTS evolution_oracle_releases (
          project TEXT NOT NULL, tool TEXT NOT NULL, revision TEXT NOT NULL,
          parent TEXT NOT NULL, reviewer TEXT NOT NULL, receipt TEXT NOT NULL,
          PRIMARY KEY(project,tool,revision));
        CREATE TABLE IF NOT EXISTS evolution_rounds (
          task TEXT NOT NULL, id TEXT NOT NULL, project TEXT NOT NULL, tool TEXT NOT NULL,
          revision TEXT NOT NULL, request TEXT NOT NULL, report TEXT, promoted INTEGER NOT NULL DEFAULT 0,
          PRIMARY KEY(task,id));
        CREATE TABLE IF NOT EXISTS release_transitions (
          task TEXT NOT NULL, authorization TEXT NOT NULL, request TEXT NOT NULL,
          result TEXT, reason TEXT, PRIMARY KEY(task,authorization));
        CREATE TABLE IF NOT EXISTS rollback_validations (
          task TEXT NOT NULL, ref TEXT NOT NULL, tool TEXT NOT NULL, version TEXT NOT NULL,
          policy TEXT NOT NULL, configuration TEXT NOT NULL, PRIMARY KEY(task,ref));
        CREATE TABLE IF NOT EXISTS evolution_issues (
          project TEXT NOT NULL, tool TEXT NOT NULL, id TEXT NOT NULL, state TEXT NOT NULL,
          occurrences INTEGER NOT NULL, history TEXT NOT NULL, PRIMARY KEY(project,tool,id));
        CREATE TABLE IF NOT EXISTS evolution_issue_evidence (
          project TEXT NOT NULL, tool TEXT NOT NULL, id TEXT NOT NULL,
          impact INTEGER NOT NULL, reproducible INTEGER NOT NULL, cause TEXT NOT NULL, run_id TEXT,
          PRIMARY KEY(project,tool,id));
        CREATE TABLE IF NOT EXISTS evolution_branches (
          project TEXT NOT NULL, tool TEXT NOT NULL, patch TEXT NOT NULL,
          task TEXT NOT NULL, round_id TEXT NOT NULL, parent TEXT, hypothesis TEXT NOT NULL,
          opened REAL NOT NULL, expires REAL NOT NULL, evidence TEXT,
          PRIMARY KEY(project,tool,patch,task,round_id));
        CREATE TABLE IF NOT EXISTS evolution_diagnostics (
          task TEXT NOT NULL, round_id TEXT NOT NULL, repair_round TEXT NOT NULL,
          evidence TEXT NOT NULL, PRIMARY KEY(task,round_id,repair_round));
        CREATE INDEX IF NOT EXISTS runs_task_finished ON runs(task, finished);
        CREATE INDEX IF NOT EXISTS runs_parent ON runs(parent);
        CREATE INDEX IF NOT EXISTS runs_finished ON runs(finished);
        CREATE INDEX IF NOT EXISTS events_kind_task_run ON events(kind, task, run_id);
        CREATE INDEX IF NOT EXISTS events_timestamp_id ON events(timestamp, id);
        CREATE INDEX IF NOT EXISTS costs_task ON costs(task);
        CREATE INDEX IF NOT EXISTS costs_timestamp ON costs(timestamp);
        CREATE INDEX IF NOT EXISTS dependencies_child ON dependencies(child_id, child_version);
        CREATE INDEX IF NOT EXISTS budget_charges_task_amount ON budget_charges(task, amount);
        CREATE INDEX IF NOT EXISTS artifacts_created ON artifacts(created);
        CREATE INDEX IF NOT EXISTS candidates_expiry ON candidates(expires) WHERE state!='deleted';
        CREATE INDEX IF NOT EXISTS checkpoint_readers_expiry ON checkpoint_readers(expires);
        """
        for statement in schema.split(";"):
            if statement.strip():
                db.execute(statement)
        if "signature" not in {r["name"] for r in db.execute("PRAGMA table_info(tools)")}:
            db.execute("ALTER TABLE tools ADD COLUMN signature TEXT")
        if version < 5:
            for row in db.execute("SELECT rowid,program_ref FROM tools WHERE state!='deleted'"):
                program = Program.model_validate_json(self.get(row["program_ref"]))
                db.execute("UPDATE tools SET signature=? WHERE rowid=?",
                           (program_signature(canonical(program)), row["rowid"]))
        db.execute("CREATE INDEX IF NOT EXISTS tools_signature_live "
                   "ON tools(signature) WHERE state!='deleted'")
        # Retained historical receipts initialize budget tombstones once. These
        # counters are control metadata and never expire with diagnostic logs.
        if version < 5:
            for row in db.execute("SELECT c.* FROM costs c LEFT JOIN budget_charges b ON c.id=b.id "
                                  "WHERE b.id IS NULL").fetchall():
                identity = digest(canonical({"task": row["task"], "run_id": row["run_id"],
                                             "data": json.loads(row["data"])}))
                amount = (row["amount"] or 0) if row["currency"] == "USD" else 0
                db.execute("INSERT INTO budget_charges VALUES (?,?,?,?)",
                           (row["id"], row["task"], amount, identity))

            db.execute("PRAGMA user_version=5")

    @contextmanager
    def read_transaction(self) -> Iterator[sqlite3.Connection]:
        """Consistent snapshot without a writer reservation on the WAL."""
        with self.lock:
            if self.db.in_transaction:
                raise sqlite3.OperationalError("cannot nest read transactions")
            self.db.execute("PRAGMA query_only=ON")
            try:
                self.db.execute("BEGIN")
                yield self.db
            finally:
                self.db.rollback()
                self.db.execute("PRAGMA query_only=OFF")

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                yield self.db
                self.db.execute("COMMIT")
            except BaseException:
                self.db.execute("ROLLBACK")
                raise

    def rows(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        with self.lock:
            return [dict(r) for r in self.db.execute(sql, params)]

    def one(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        with self.lock:
            row = self.db.execute(sql, params).fetchone()
            return dict(row) if row is not None else None

    def put(self, content: bytes) -> str:
        key = digest(content)
        path = self.objects / key[:2] / key[2:]
        path.parent.mkdir(exist_ok=True)
        # Publish complete bytes atomically; readers never see a half-written object.
        if not path.is_file():
            descriptor, temporary = tempfile.mkstemp(prefix=".stage-", dir=path.parent)
            try:
                with os.fdopen(descriptor, "wb") as stream:
                    stream.write(content)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, path)
            finally:
                if os.path.isfile(temporary):
                    os.unlink(temporary)
        return "artifact:sha256/" + key

    def object_path(self, ref: str) -> Path:
        if not re.fullmatch(r"artifact:sha256/[a-f0-9]{64}", ref):
            raise ATRError("invalid_ref", "invalid managed object reference")
        key = ref.rsplit("/", 1)[-1]
        path = self.objects / key[:2] / key[2:]
        if path.is_symlink() or path.parent.is_symlink():
            raise ATRError("invalid_ref", "managed object cannot be a symbolic link")
        return path

    def get(self, ref: str) -> bytes:
        try:
            content = self.object_path(ref).read_bytes()
            if digest(content) != ref.rsplit("/", 1)[-1]:
                raise ATRError("object_corrupt", "managed object integrity failed")
            return content
        except FileNotFoundError as exc:
            raise ATRError("missing_artifact", "managed object no longer available") from exc

    def artifact(self, run_id: str, name: str, content: bytes, now: datetime,
                 mime: str = "text/plain") -> Artifact:
        # The public artifact surface is text/JSON; binary output must be explicitly encoded.
        decoded = content.decode("utf-8", errors="replace")
        try:
            structured = json.loads(decoded)
        except ValueError:
            content = self.redactor.text(decoded).encode()
        else:
            # Redact values, then serialize: replacing text inside JSON can turn
            # null/numbers or escaped credentials into an invalid document.
            content = canonical(self.redactor.data(structured)).encode()
            if mime == "text/plain":
                mime = "application/json"
        with self.transaction() as db:
            ref = self.put(content)
            db.execute("INSERT OR IGNORE INTO artifacts VALUES (?,?,?,?,?,?)",
                       (ref, run_id, name, mime, len(content), now.timestamp()))
        return Artifact(ref=ref, type=mime, size_bytes=len(content), name=name)

    def read_artifact(self, ref: str, offset: int = 0, limit: int = 4096,
                      *, complete_utf8: bool = False) -> dict[str, Any]:
        if not 0 <= offset or not 1 <= limit <= 16000:
            raise ATRError("invalid_range", "offset must be nonnegative, limit must be 1..16000")
        if complete_utf8 and limit < 4:
            raise ATRError("invalid_range", "UTF-8 pages need at least four bytes")
        row = self.one("SELECT * FROM artifacts WHERE ref=?", (ref,))
        if not row:
            raise ATRError("not_found", "artifact is not a public run output")
        with self.object_path(ref).open("rb") as stream:
            stream.seek(offset)
            content = stream.read(limit)
        if complete_utf8:
            try:
                text = content.decode("utf-8")
            except UnicodeDecodeError as exc:
                if (exc.reason != "unexpected end of data" or exc.end != len(content)
                        or offset + len(content) >= row["size"]):
                    raise ATRError("invalid_range", "offset must begin at a UTF-8 boundary") from exc
                content = content[:exc.start]
                text = content.decode("utf-8")
        else:
            text = content.decode("utf-8", errors="replace")
        return {"ref": ref, "offset": offset, "next_offset": offset + len(content),
                "total_bytes": row["size"], "text": text,
                "trust": "untrusted",
                "truncated": offset + len(content) < row["size"]}

    def emit(self, kind: str, now: datetime, *, task: str | None = None,
             run_id: str | None = None, tool_id: str | None = None,
             version: str | None = None, **data: Any) -> None:
        event = Event(event_id=uuid4().hex, kind=kind, timestamp=now,
                      root_task_id=task, run_id=run_id, tool_id=tool_id, version=version,
                      data=self.redactor.data(data))
        encoded = canonical(event)
        with self.transaction() as db:
            db.execute("INSERT INTO events VALUES (?,?,?,?,?,?)",
                       (event.event_id, kind, task, run_id, now.timestamp(), encoded))

    def export_events(self, path: Path) -> int:
        # Explicit operator action; no perpetual duplicate plaintext event log.
        rows = self.rows("SELECT data FROM events ORDER BY timestamp,id")
        with path.open("w", encoding="utf-8") as stream:
            for row in rows:
                stream.write(row["data"] + "\n")
        return len(rows)

    def enabled(self, name: str) -> bool:
        row = self.one("SELECT value FROM switches WHERE name=?", (name,))
        if row is None:
            raise ATRError("invalid_switch", "unknown control switch")
        return bool(row["value"])

    def close(self) -> None:
        with self.lock:
            self.db.close()
