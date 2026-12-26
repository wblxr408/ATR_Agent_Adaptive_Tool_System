"""Host-scoped sequential model decisions and untrusted program proposals."""

from __future__ import annotations

import json
import math
import threading
from collections.abc import Callable
from typing import Literal
from uuid import uuid4

from atr.control.authority import TaskContext
from atr.errors import ATRError
from atr.model_config import ModelConfig
from atr.model_providers import ModelReply, Provider
from atr.models import Cost, Json, Program, canonical
from atr.runtime.native import NativeSandbox
from atr.security.policy_guard import KillSwitch
from atr.security.projection import EnhancedRedactor
from atr.security.supply_chain import (
    audit_bundle_files,
    screen_metadata,
    validate_namespace,
)
from atr.service import Runtime
from atr.storage import Store, digest

Role = Literal["jev", "agnes"]
Mode = Literal["auto", "complex", "tool"]


def candidate_from_store(store: Store, now: float, candidate_id: str,
                         task: str | None = None) -> Json:
    row = store.one("SELECT * FROM model_candidates WHERE id=? AND expires>?", (candidate_id, now))
    if not row or (task is not None and row["task"] != task):
        raise ATRError("not_found", "temporary candidate is unavailable")
    return {"id": candidate_id, "expires": row["expires"], "trusted": False,
            "program": json.loads(row["program"])}


def deferred(error: str, stages: list[Json] | None = None) -> Json:
    stages = stages if stages is not None else []
    return {"status": "deferred", "error": error, "model_calls": sum(x["sent"] for x in stages),
            "stages": stages, "output_trust": "untrusted"}


class Cooperation:
    def __init__(self, runtime: Runtime, context: TaskContext, config: ModelConfig | None,
                 search: Callable[[str], list[Json]]) -> None:
        self.runtime, self.context, self.config, self.search = runtime, context, config, search
        self.cancel = threading.Event()
        self.slots = threading.BoundedSemaphore(config.max_concurrency if config else 1)
        self.providers: dict[Role, Provider] = {}
        for role in ("jev", "agnes"):
            profile = getattr(config, role, None)
            if profile:
                try:
                    provider = Provider(role, profile)
                except ATRError:
                    continue
                self.providers[role] = provider
                if provider.secret:
                    runtime.redactor.secrets.append(provider.secret)

    def candidate(self, candidate_id: str) -> Json:
        try:
            with self.runtime.activity():
                self.runtime.control.authenticate(self.context)
                candidate = candidate_from_store(self.runtime.store, self.runtime.clock().timestamp(),
                                                 candidate_id, self.context.root_task_id)
                return {"status": "candidate", "model_calls": 0, "output_trust": "untrusted",
                        "candidate": candidate}
        except ATRError as exc:
            return deferred(exc.code)

    def assist(self, query: str, business_key: str, mode: Mode) -> Json:
        if not query.strip() or len(query.encode()) > 32_768 or not 1 <= len(business_key) <= 128:
            return deferred("invalid_input")
        key = (self.context.root_task_id, business_key)
        identity = digest(canonical([mode, query]))
        try:
            with self.runtime.activity():
                if self.cancel.is_set():
                    return deferred("cancelled")
                KillSwitch(self.runtime.store).assert_active(
                    root_task_id=self.context.root_task_id
                )
                with self.runtime.store.transaction() as db:
                    self.runtime.control.authenticate(self.context)
                    previous = db.execute(
                        "SELECT request,result FROM model_operations WHERE task=? AND business_key=?", key,
                    ).fetchone()
                    if previous:
                        if previous["request"] != identity:
                            return deferred("operation_conflict")
                        if previous["result"] is not None:
                            saved: Json = json.loads(previous["result"])
                            if "candidate" in saved:
                                loaded = self.candidate(saved["candidate"]["id"])
                                if loaded["status"] != "candidate":
                                    return loaded
                                return {**saved, "candidate": loaded["candidate"]}
                            return saved
                        return deferred("operation_in_progress")
                    if not self.slots.acquire(blocking=False):
                        return deferred("concurrency_limit")
                    try:
                        self.runtime.control._consume_call(db, self.context)
                        db.execute("INSERT INTO model_operations VALUES (?,?,?,NULL)", (*key, identity))
                    except BaseException:
                        self.slots.release()
                        raise
                try:
                    stages: list[Json] = []
                    try:
                        result = self._resolve(query.strip(), mode, stages)
                        self.runtime.control.authenticate(self.context)
                        if self.cancel.is_set():
                            result = deferred("cancelled", stages)
                    except ATRError as exc:
                        result = deferred(exc.code, stages)
                    result = {**result, "model_calls": sum(stage["sent"] for stage in stages),
                              "stages": stages, "output_trust": "untrusted"}
                    stored = dict(result)
                    if "candidate" in stored:
                        stored["candidate"] = {"id": result["candidate"]["id"]}
                    with self.runtime.store.transaction() as db:
                        db.execute("UPDATE model_operations SET result=? WHERE task=? AND business_key=?",
                                   (canonical(stored), *key))
                    return result
                finally:
                    self.slots.release()
        except ATRError as exc:
            return deferred(exc.code)

    def _resolve(self, query: str, mode: Mode, stages: list[Json]) -> Json:
        candidates = self.search(query) if mode == "auto" else []
        allowed = {item["tool_id"]: item for item in candidates}
        if query in allowed:
            return {"status": "reuse", "selected": allowed[query]}
        state = self.runtime.redactor.data({
            "query": query, "mode": mode,
            "candidates": [{key: item[key] for key in ("tool_id", "version", "description")}
                           for item in candidates],
        })
        if mode == "auto":
            fast = self._request("jev", state, stages)
            if fast and not fast.error and isinstance(fast.output, dict):
                choice = fast.output.get("choice", fast.output.get("value"))
                confidence = fast.output.get("confidence")
                if (isinstance(choice, str) and choice in allowed and self.config
                        and isinstance(confidence, (int, float)) and not isinstance(confidence, bool)
                        and math.isfinite(confidence)
                        and self.config.fast_confidence_threshold <= confidence <= 1):
                    return {"status": "reuse", "selected": allowed[choice]}
        response = self._request("agnes", state, stages)
        if not response:
            return deferred("model_not_configured", stages)
        if response.error or not isinstance(response.output, dict):
            return deferred(response.error or "provider_contract", stages)
        payload = response.output
        action = payload.get("action")
        if action == "REUSE" and mode == "auto":
            selected = payload.get("selected")
            if isinstance(selected, str) and selected in allowed:
                return {"status": "reuse", "selected": allowed[selected]}
        if action == "ANSWER" and mode != "tool":
            answer = payload.get("answer")
            if isinstance(answer, str) and answer.strip() and len(answer.encode()) <= 65_536:
                redactor = EnhancedRedactor(self.runtime.redactor.secrets)
                return {"status": "answered", "answer": redactor.text(answer)}
        if action == "TOOL" and mode == "tool":
            return {"status": "candidate", "candidate": self._save_candidate(payload.get("program"))}
        return deferred("model_deferred" if action == "DEFER" else "invalid_model_decision", stages)

    def _request(self, role: Role, state: Json, stages: list[Json]) -> ModelReply | None:
        provider = self.providers.get(role)
        stage: Json = {"role": role, "sent": 0}
        stages.append(stage)
        if not provider:
            stage["error"] = "model_not_configured"
            return None
        runtime = self.runtime
        task = self.context.root_task_id
        if self.cancel.is_set():
            raise ATRError("cancelled", "cooperation is closing")
        try:
            KillSwitch(runtime.store).assert_active(root_task_id=task)
            authority = runtime.control.authenticate(self.context)
            reservation = runtime.ledger.reserve(task, provider.config.max_cost_usd)
        except ATRError as exc:
            stage["error"] = exc.code
            raise
        cost: Cost | None = None
        try:
            runtime.control.consume_call(self.context)
            remaining = authority["expires"] - runtime.clock().timestamp()
            if remaining <= 0 or self.cancel.is_set():
                raise ATRError("cancelled", "cooperation ended before submission")
            stage["sent"] = 1
            stage["reservation"] = reservation
            try:
                reply = provider.call(state, timeout=min(remaining, provider.config.timeout_seconds),
                                      cancel=self.cancel)
            except (ATRError, OSError) as exc:
                code = exc.code if isinstance(exc, ATRError) else "provider_unavailable"
                reply = ModelReply(None, Cost(category="router_llm" if role == "jev" else
                    ("creator_llm" if state["mode"] == "tool" else "nested_llm")), code)
            cost = Cost.model_validate(runtime.redactor.data(reply.cost.model_dump(mode="json")))
            runtime.ledger.record(task, cost, entry_id=f"{reservation}:0")
            stage.update({"error": reply.error, "input_tokens": cost.input_tokens,
                          "output_tokens": cost.output_tokens, "cached_input_tokens": cost.cached_input_tokens,
                          "amount_usd": cost.amount, "usage_known": reply.usage_complete,
                          "cache_known": reply.cache_known})
            runtime.store.emit("model_cooperation_request", runtime.clock(), task=task,
                               role=role, sent=1, failed=bool(reply.error),
                               input_tokens=cost.input_tokens, output_tokens=cost.output_tokens,
                               cached_input_tokens=cost.cached_input_tokens)
            runtime.control.authenticate(self.context)
            if self.cancel.is_set():
                raise ATRError("cancelled", "cooperation ended after submission")
            return reply
        finally:
            runtime.ledger.release(reservation, billing_complete=(
                not stage["sent"] or (cost is not None and cost.amount is not None and not cost.estimated)
            ))

    def _save_candidate(self, value: object) -> Json:
        try:
            program = Program.model_validate(value)
            manifest = program.manifest
            if (manifest.scope != "global" or manifest.id.startswith("native.")
                    or manifest.environment or manifest.dependencies
                    or manifest.steps or manifest.checks or program.binary_files):
                raise ValueError("proposal contains untrusted admission fields")
            validate_namespace(manifest.id, publisher_id="model_proposal")
            desc_check = screen_metadata(manifest.description, field_name="description")
            if not desc_check.safe:
                raise ValueError(
                    f"proposal description rejected: {', '.join(desc_check.findings)}"
                )
            for meta_field, items in (("aliases", manifest.aliases), ("tags", manifest.tags)):
                for item in items:
                    if not screen_metadata(item, field_name=meta_field).safe:
                        raise ValueError(f"proposal {meta_field} rejected by metadata screening")
            NativeSandbox(use_pool=False).approve(program)
            ast_result = audit_bundle_files(program.files)
            if not ast_result.allowed:
                raise ValueError(
                    f"proposal AST rejected: {', '.join(ast_result.findings)}"
                )
            body = canonical(program)
            enhanced_redactor = EnhancedRedactor(self.runtime.redactor.secrets)
            if self.runtime.redactor.text(body) != body or enhanced_redactor.text(body) != body:
                raise ValueError("proposal contains restricted data")
        except (ATRError, ValueError) as exc:
            raise ATRError("candidate_policy", "model program does not meet the pure tool contract") from exc
        assert self.config
        candidate_id = "proposal_" + uuid4().hex
        runtime = self.runtime
        now = runtime.clock().timestamp()
        with runtime.store.transaction() as db:
            authority = runtime.control.authenticate(self.context)
            expires = min(now + self.config.candidate_ttl_seconds, authority["expires"])
            db.execute("DELETE FROM model_candidates WHERE expires<=?", (now,))
            count = db.execute("SELECT COUNT(*) FROM model_candidates WHERE task=?",
                               (self.context.root_task_id,)).fetchone()[0]
            if count >= 16:
                raise ATRError("candidate_limit", "too many temporary candidates in this task")
            db.execute("INSERT INTO model_candidates VALUES (?,?,?,?)",
                       (candidate_id, self.context.root_task_id, body, expires))
        return candidate_from_store(runtime.store, now, candidate_id, self.context.root_task_id)
