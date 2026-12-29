from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4

from atr.contracts import validate_operation_inputs
from atr.control.cache import ValidatedCache
from atr.errors import ATRError
from atr.models import Manifest, Program, Settings, State, canonical
from atr.policy import Policy
from atr.retrieval import HybridRetriever, RetrievalDoc, native_intents
from atr.roi_gate import analyze_prompt_intent
from atr.storage import Store, program_signature

ACTIVE = (State.TEMPORARY, State.PERSISTENT)
RESTRICTED = (State.DELETED, State.DISABLED, State.QUARANTINED)


def signature(program: Program) -> str:
    return program_signature(canonical(program))


class Registry:
    def __init__(self, store: Store, policy: Policy, settings: Settings,
                 project_key: str, environment: str, clock: Callable[[], datetime]) -> None:
        self.cache = ValidatedCache()
        self.store, self.policy, self.settings = store, policy, settings
        self.project_key, self.environment, self.clock = project_key, environment, clock

    def program(self, tool_id: str, version: str | None = None) -> tuple[Program, dict[str, Any]]:
        if version is None:
            active = self.store.one("SELECT version FROM active WHERE id=?", (tool_id,))
            if not active:
                raise ATRError("not_found", "tool has no selected version")
            version = active["version"]
        row = self.store.one("SELECT * FROM tools WHERE id=? AND version=?", (tool_id, version))
        if not row or row["state"] == State.DELETED:
            raise ATRError("not_found", "tool version is not available")
        return self.cache.program(row["program_ref"], self.store.get(row["program_ref"])), row

    def candidate(self, candidate_id: str, *, archived: bool = False) -> tuple[Program, dict[str, Any]]:
        row = self.store.one("SELECT * FROM candidates WHERE id=?", (candidate_id,))
        if not row or row["state"] == State.DELETED or (
            not archived and (row["state"] != State.CANDIDATE
                              or row["expires"] <= self.clock().timestamp())):
            raise ATRError("not_found", "candidate is expired or unavailable")
        return self.cache.program(row["program_ref"], self.store.get(row["program_ref"])), row

    def compatible(self, manifest: Manifest, inputs: dict[str, Any] | None = None,
                   side_effect: str | None = None, output_schema: dict[str, Any] | None = None) -> bool:
        try:
            if output_schema is not None and manifest.output_schema != output_schema:
                # General JSON Schema subsumption is undecidable for some extensions.
                # Require equal declared output contracts rather than guess compatibility.
                return False
            self.policy.validate_manifest(manifest, self.project_key, self.environment)
            if inputs is not None and not self.cache.is_valid(manifest.input_schema, inputs):
                return False
            if side_effect is not None:
                levels = {"pure": 0, "read_only": 1, "workspace_write": 2, "external_write": 3}
                if levels[manifest.side_effect] > levels[side_effect]:
                    return False
        except (ATRError, ValueError):
            return False
        return True

    @staticmethod
    def body(manifest: Manifest) -> str:
        return " ".join([manifest.id, manifest.description, *manifest.aliases, *manifest.tags,
                         canonical(manifest.input_schema), canonical(manifest.output_schema)])

    def search(self, query: str, *, inputs: dict[str, Any] | None = None,
               side_effect: str | None = None, limit: int = 3,
               include_inactive: bool = False, output_schema: dict[str, Any] | None = None,
               tool_versions: dict[str, str] | None = None,
               include_candidates: bool = True, intent_search: bool = False) -> list[dict[str, Any]]:
        if not 1 <= limit <= 20 or len(query) > 4096:
            raise ATRError("invalid_query", "search limit must be 1..20 and query <=4096 characters")
        now = self.clock().timestamp()
        result: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        if intent_search:
            query = query.strip()
            features = analyze_prompt_intent(query)
            if features.negated or features.conceptual:
                return []

        def eligible_manifest(row: dict[str, Any]) -> Manifest | None:
            manifest = self.cache.matching_manifest(row["manifest"], inputs)
            if intent_search and inputs is not None and validate_operation_inputs(row["id"], inputs):
                return None
            if manifest is not None and self.compatible(manifest, None, side_effect, output_schema):
                return manifest
            return None

        def consider(row: dict[str, Any], exact: bool) -> None:
            key = row["entity"], row["id"]
            if key in seen:
                return
            seen.add(key)
            manifest = eligible_manifest(row)
            if manifest is not None:
                result.append({"id": row["id"], "version": manifest.version,
                               "entity": row["entity"], "description": manifest.description[:240],
                               "state": row["state"], "exact": exact,
                               "reviewed": bool(row["reviewed"])})

        tools = """SELECT 'tool' AS entity,t.id,t.version,t.manifest,t.state,t.reviewed
                   FROM tools t JOIN active a ON t.id=a.id AND t.version=a.version
                   WHERE t.state NOT IN ('deleted','disabled','quarantined')"""
        params: tuple[Any, ...] = ()
        if not include_inactive:
            tools += " AND t.state IN ('temporary','persistent') AND t.reviewed=1"
        if tool_versions is not None:
            tools += " AND (t.id,t.version) IN (SELECT key,value FROM json_each(?))"
            params = (canonical(tool_versions),)
        candidates = """SELECT 'candidate' AS entity,id,NULL AS version,manifest,state,0 AS reviewed
                        FROM candidates WHERE state='candidate' AND expires>?"""
        sources = [(tools, params, "t.id")]
        if include_candidates and tool_versions is None:
            sources.append((candidates, (now,), "id"))

        if intent_search:
            # A versioned identifier is a pin, never a bag of search terms.
            pin = re.fullmatch(r"([\w.-]+)@(v\d+)", query)
            if pin or re.fullmatch(r"native\.[\w.-]+(?:@\S*)?", query):
                target = pin[1] if pin else query
                row = self.store.one(tools + " AND t.id=?", (*params, target))
                if row and (not pin or row["version"] == pin[2]):
                    consider(row, True)
                return result

        # Primary-key hits need neither an FTS query nor an alias scan.
        for sql, args, column in sources:
            row = self.store.one(sql + f" AND {column}=?", (*args, query))
            if row:
                consider(row, True)
                if len(result) == limit:
                    return result

        # Aliases may contain only punctuation. Resolve them independently of the
        # tokenizer, including inactive records removed from the FTS index.
        for sql, args, _ in sources:
            aliases = """ AND (json_extract(manifest,'$.id')=? OR
                         EXISTS (SELECT 1 FROM json_each(manifest,'$.aliases') WHERE value=?))"""
            for row in self.store.rows(sql + aliases, (*args, query, query)):
                consider(row, True)
                if len(result) == limit:
                    return result

        if intent_search:
            # Use the same version, project, reviewed-state and contract filters
            # as normal lookup. Do not add terms to the model-visible schema.
            for tool in native_intents(query):
                row = self.store.one(tools + " AND t.id=?", (*params, tool))
                if row:
                    consider(row, False)
                    if len(result) == limit:
                        return result
            if tool_versions is not None:
                # MCP discovery is already scoped to a bounded, pinned catalog.
                # Use only approved metadata; raw schema tokens (e.g. object)
                # must not cause extra tool definitions to reach the model.
                if result:
                    return result
                docs = []
                eligible_rows = {}
                for row in self.store.rows(tools, params):
                    manifest = eligible_manifest(row)
                    if manifest is None:
                        continue
                    eligible_rows[row["id"]] = row
                    docs.append(RetrievalDoc(
                        row["id"], manifest.version, aliases=manifest.aliases,
                        operations=manifest.tags, description=manifest.description,
                    ))
                for hit in HybridRetriever(docs).rank(query, limit=limit):
                    if not hit.negative_hit and hit.score > 0:
                        consider(eligible_rows[hit.doc_id], hit.exact)
                return result

        tokens = re.findall(r"\w+", query, re.UNICODE)[:20]
        if tokens:
            match = " OR ".join(f'"{token}"' for token in tokens)
            eligible = " UNION ALL ".join(sql for sql, _, _ in sources)
            arguments = tuple(arg for _, args, _ in sources for arg in args)
            hits = self.store.rows(f"""WITH eligible AS ({eligible})
                SELECT e.* FROM search JOIN eligible e ON e.entity=search.entity
                  AND e.id=search.id AND (e.version IS NULL OR e.version=search.version)
                WHERE search MATCH ? ORDER BY rank""", (*arguments, match))
            for row in hits:
                consider(row, False)
                if len(result) == limit:
                    break
        return result

    def capture(self, program: Program, task: str, run_id: str) -> str | None:
        if not self.store.enabled("auto_create"):
            return None
        sig = signature(program)
        now = self.clock()
        candidate_id = "candidate." + uuid4().hex
        with self.store.transaction() as db:
            if db.execute("SELECT 1 FROM tools WHERE signature=? AND state!='deleted'", (sig,)).fetchone():
                return None
            existing = db.execute("SELECT id,state,expires FROM candidates WHERE signature=?", (sig,)).fetchone()
            if existing and existing["state"] == State.CANDIDATE and existing["expires"] > now.timestamp():
                return str(existing["id"])
            if existing:
                db.execute("DELETE FROM search WHERE entity='candidate' AND id=?", (existing["id"],))
                db.execute("DELETE FROM candidates WHERE id=?", (existing["id"],))
            ref = self.store.put(canonical(program).encode())
            db.execute("INSERT INTO candidates VALUES (?,?,?,?,?,?,?,?,?)", (
                candidate_id, ref, sig, canonical(program.manifest), now.timestamp(),
                (now + timedelta(days=self.settings.candidate_days)).timestamp(),
                task, run_id, State.CANDIDATE))
            db.execute("INSERT INTO search VALUES (?,?,?,?)", (
                "candidate", candidate_id, program.manifest.version, self.body(program.manifest)))
        self.store.emit("candidate_saved", now, task=task, run_id=run_id, candidate_id=candidate_id)
        return candidate_id

    def _dependencies(self, manifest: Manifest) -> None:
        seen: set[tuple[str, str]] = set()

        def visit(tool_id: str, version: str, depth: int) -> None:
            if tool_id == manifest.id or depth > 16:
                raise ATRError("dependency_cycle", "tool dependency cycle or depth limit")
            if (tool_id, version) in seen:
                return
            seen.add((tool_id, version))
            program, row = self.program(tool_id, version)
            if not row["reviewed"] or row["state"] in RESTRICTED:
                raise ATRError("dependency_unavailable", "dependencies must be reviewed and available")
            child = program.manifest
            evidence = json.loads(row["review"]) if row["review"] else {}
            if evidence.get("environment") is not None and evidence["environment"] != self.environment:
                raise ATRError("environment_mismatch", "dependency environment requires revalidation")
            self.policy.validate_manifest(child, self.project_key, self.environment)
            levels = {"pure": 0, "read_only": 1, "workspace_write": 2, "external_write": 3}
            if levels[child.side_effect] > levels[manifest.side_effect]:
                raise ATRError("permission_escalation", "workflow understates dependency side effects")
            for capability in ("file_read", "file_write", "network", "secrets"):
                if not set(getattr(child.permissions, capability)) <= set(
                        getattr(manifest.permissions, capability)):
                    raise ATRError("permission_escalation", "workflow must declare dependency capabilities")
            for dependency in child.dependencies:
                visit(dependency.tool_id, dependency.version, depth + 1)
        for dependency in manifest.dependencies:
            visit(dependency.tool_id, dependency.version, 0)

    def create(self, program: Program, task: str, base_version: str | None = None) -> dict[str, Any]:
        self.policy.validate_manifest(program.manifest, self.project_key, self.environment)
        self._dependencies(program.manifest)
        now = self.clock()
        sig = signature(program)
        manifest = program.manifest
        with self.store.transaction() as db:
            self._dependencies(manifest)
            if base_version is None:
                duplicate = db.execute("SELECT * FROM tools WHERE signature=? AND state!='deleted'",
                                       (sig,)).fetchone()
                if duplicate:
                    return {"created": False, "tool_id": duplicate["id"], "version": duplicate["version"],
                            "state": duplicate["state"], "review_required": not bool(duplicate["reviewed"])}
            active = db.execute("SELECT version FROM active WHERE id=?", (manifest.id,)).fetchone()
            if active and base_version is None:
                raise ATRError("base_version_required", "updates must name the selected base_version")
            if base_version is not None:
                if not active or active["version"] != base_version:
                    raise ATRError("stale_version", "selected tool version changed")
                if int(manifest.version[1:]) <= int(base_version[1:]):
                    raise ATRError("invalid_version", "new version must increase")
            if db.execute("SELECT 1 FROM tools WHERE id=? AND version=?", (
                    manifest.id, manifest.version)).fetchone():
                raise ATRError("immutable_version", "tool version already exists")
            self._consume_creation(db, task)
            repairing = base_version is not None and db.execute(
                "SELECT 1 FROM tools WHERE id=? AND state='quarantined'", (manifest.id,)).fetchone()
            if repairing:
                repairs = db.execute("SELECT repairs FROM task_budget WHERE task=?", (task,)).fetchone()[0]
                if repairs >= self.settings.max_repairs:
                    raise ATRError("repair_budget", "task tool repair budget exhausted")
                db.execute("UPDATE task_budget SET repairs=repairs+1 WHERE task=?", (task,))
            self._insert_version(db, program, now.timestamp())
            if not active:
                db.execute("INSERT INTO active VALUES (?,?)", (manifest.id, manifest.version))
            for candidate in db.execute("SELECT id FROM candidates WHERE signature=?", (sig,)).fetchall():
                db.execute("UPDATE candidates SET state='archived' WHERE id=?", (candidate["id"],))
                db.execute("DELETE FROM search WHERE entity='candidate' AND id=?", (candidate["id"],))
        self.store.emit("tool_created", now, task=task, tool_id=manifest.id, version=manifest.version)
        return {"created": True, "tool_id": manifest.id, "version": manifest.version,
                "state": State.TEMPORARY, "review_required": True}

    def _consume_creation(self, db: sqlite3.Connection, task: str) -> None:
        db.execute("INSERT OR IGNORE INTO task_budget(task) VALUES (?)", (task,))
        used = db.execute("SELECT creations FROM task_budget WHERE task=?", (task,)).fetchone()[0]
        authority = db.execute("SELECT max_creations FROM task_authority WHERE id=?", (task,)).fetchone()
        limit = self.settings.max_creations_per_task
        if authority:
            limit = min(limit, authority[0])
        if used >= limit:
            raise ATRError("creation_budget", "task tool creation budget exhausted")
        db.execute("UPDATE task_budget SET creations=creations+1 WHERE task=?", (task,))

    def _insert_version(self, db: sqlite3.Connection, program: Program, now: float,
                        review: dict[str, Any] | None = None) -> None:
        manifest = program.manifest
        serialized = canonical(program)
        ref = self.store.put(serialized.encode())
        db.execute("""INSERT INTO tools
            (id,version,program_ref,manifest,state,created,window_start,reviewed,review,signature)
            VALUES (?,?,?,?,?,?,?,?,?,?)""", (manifest.id, manifest.version, ref, canonical(manifest),
                State.TEMPORARY, now, now, int(review is not None),
                canonical(review) if review is not None else None, program_signature(serialized)))
        for dep in manifest.dependencies:
            db.execute("INSERT INTO dependencies VALUES (?,?,?,?)", (
                manifest.id, manifest.version, dep.tool_id, dep.version))
        db.execute("INSERT INTO search VALUES (?,?,?,?)", (
            "tool", manifest.id, manifest.version, self.body(manifest)))

    def promote_evaluated(self, db: sqlite3.Connection, program: Program, task: str,
                          parent: str | None, review: dict[str, Any]) -> None:
        """Publish within the host's transaction that binds evaluation and approval."""
        manifest = program.manifest
        self.policy.validate_manifest(manifest, self.project_key, self.environment)
        self._dependencies(manifest)
        active = db.execute("SELECT version FROM active WHERE id=?", (manifest.id,)).fetchone()
        if (active["version"] if active else None) != parent:
            raise ATRError("stale_version", "active version changed after evaluation")
        if db.execute("SELECT 1 FROM tools WHERE id=? AND version=?",
                      (manifest.id, manifest.version)).fetchone():
            raise ATRError("immutable_version", "tool version already exists")
        self._consume_creation(db, task)
        self._insert_version(db, program, self.clock().timestamp(), review)
        db.execute("INSERT INTO active VALUES (?,?) ON CONFLICT(id) DO UPDATE SET version=excluded.version",
                   (manifest.id, manifest.version))

    def referenced(self, tool_id: str, version: str) -> bool:
        # Protect transitive dependency chains through archived intermediate versions.
        def protected(child: tuple[str, str], seen: set[tuple[str, str]]) -> bool:
            if child in seen:
                return False
            seen.add(child)
            parents = self.store.rows("""SELECT t.* FROM dependencies d JOIN tools t
                ON d.parent_id=t.id AND d.parent_version=t.version
                WHERE d.child_id=? AND d.child_version=? AND t.state!='deleted'""", child)
            return any(p["state"] in ACTIVE or protected((p["id"], p["version"]), seen)
                       for p in parents)
        return protected((tool_id, version), set())

    def stats(self, tool_id: str, version: str) -> dict[str, int]:
        _, row = self.program(tool_id, version)
        runs = self.store.rows("""SELECT * FROM runs WHERE tool_id=? AND version=?
            AND epoch=? AND review_run=0""", (tool_id, version, row["epoch"]))
        eligible = [r for r in runs if r["eligible"]]
        inputs_by_task: dict[str, set[str]] = {}
        for run in eligible:
            inputs_by_task.setdefault(run["task"], set()).add(run["input_key"])
        return {"total_calls": len(runs), "eligible_uses": len(eligible),
                "failed_calls": sum(json.loads(r["result"])["status"] in (
                    "failed", "timed_out", "cancelled") for r in runs),
                "direct_uses": sum(not r["parent"] for r in runs),
                "indirect_uses": sum(bool(r["parent"]) for r in runs),
                "distinct_root_tasks": len({r["task"] for r in eligible}),
                "distinct_inputs": len({r["input_key"] for r in eligible}),
                "same_task_distinct_inputs": max((len(values) for values in inputs_by_task.values()), default=0)}

    def delete(self, tool_id: str, version: str | None = None, *, purge: bool = False) -> dict[str, Any]:
        _, row = self.program(tool_id, version)
        version = row["version"]
        if self.referenced(tool_id, version):
            raise ATRError("dependency_protected", "version is required by an active dependency chain")
        if self.store.one("SELECT id FROM runs WHERE tool_id=? AND version=? AND finished IS NULL",
                          (tool_id, version)):
            raise ATRError("running_reference", "version has an unfinished execution")
        now = self.clock()
        state = State.DELETED if purge else State.ARCHIVED
        with self.store.transaction() as db:
            if self.referenced(tool_id, version):
                raise ATRError("dependency_protected", "version is required by an active dependency chain")
            if db.execute("SELECT 1 FROM runs WHERE tool_id=? AND version=? AND finished IS NULL",
                          (tool_id, version)).fetchone():
                raise ATRError("running_reference", "version has an unfinished execution")
            db.execute("UPDATE tools SET state=?,archived=? WHERE id=? AND version=?",
                       (state, now.timestamp(), tool_id, version))
            db.execute("DELETE FROM search WHERE entity='tool' AND id=? AND version=?", (tool_id, version))
            if purge:
                db.execute("DELETE FROM active WHERE id=? AND version=?", (tool_id, version))
        self.store.emit("tool_deleted" if purge else "tool_archived", now,
                        tool_id=tool_id, version=version)
        return {"tool_id": tool_id, "version": version, "state": state}

    def rollback(self, tool_id: str, version: str, *, expected_active: str | None = None) -> dict[str, str]:
        with self.store.transaction() as db:
            self.rollback_bound(db, tool_id, version, expected_active=expected_active)
        self.store.emit("tool_rollback", self.clock(), tool_id=tool_id, version=version)
        return {"tool_id": tool_id, "version": version}

    def rollback_bound(self, db: sqlite3.Connection, tool_id: str, version: str, *,
                       expected_active: str | None) -> None:
        program, row = self.program(tool_id, version)
        self.policy.validate_manifest(program.manifest, self.project_key, self.environment)
        self._dependencies(program.manifest)
        if not row["reviewed"] or row["state"] not in ACTIVE:
            raise ATRError("review_required", "rollback requires an active reviewed version")
        if expected_active is not None:
            if not db.execute("UPDATE active SET version=? WHERE id=? AND version=?",
                              (version, tool_id, expected_active)).rowcount:
                raise ATRError("stale_version", "active version no longer matches the failed version")
        else:
            db.execute("INSERT INTO active VALUES (?,?) ON CONFLICT(id) DO UPDATE SET version=excluded.version",
                       (tool_id, version))
