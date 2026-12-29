"""Host-owned native sessions; model calls cannot grant execution trust."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from jsonschema import Draft202012Validator

from atr.capability_contract import record
from atr.control.authority import BehaviorRule, ResourceScope, TaskContext, TrustedCase
from atr.devtools import DEV_OPERATIONS
from atr.errors import ATRError
from atr.model_config import ProviderConfig, load_config
from atr.model_cooperation import Cooperation, Mode, deferred
from atr.model_providers import Provider
from atr.models import (
    CreateRequest,
    ExecuteRequest,
    ExecutionResult,
    Intent,
    Json,
    Program,
    Route,
    Settings,
    canonical,
)
from atr.native_operators import high_roi_builtins
from atr.native_tools import COMPACT_WORKFLOW, builtins, compact_workflow
from atr.policy import Policy
from atr.runtime.native import NativeSandbox
from atr.runtime.sandbox import SandboxSpec
from atr.security.policy_guard import KillSwitch
from atr.security.supply_chain import (
    audit_bundle_files,
    screen_metadata,
    validate_namespace,
)
from atr.service import Runtime
from atr.skills import Catalog, Skill
from atr.storage import digest


@contextmanager
def admission_lock(home: Path) -> Iterator[None]:
    """Serialize first admission across Codex and CC, not their actual executions."""
    home.mkdir(parents=True, exist_ok=True)
    with (home / "native-admission.lock").open("a+b") as lock:
        if lock.tell() == 0:
            lock.write(b"0")
            lock.flush()
        deadline = time.monotonic() + 20
        while True:
            try:
                lock.seek(0)
                if sys.platform == "win32":
                    import msvcrt

                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if time.monotonic() >= deadline:
                    raise ATRError(
                        "native_busy", "native admission is busy; retry after operator setup"
                    ) from exc
                time.sleep(0.05)
        try:
            yield
        finally:
            lock.seek(0)
            if sys.platform == "win32":
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


class NativeSession:
    def __init__(self, home: Path, *, package: str | None = None, client: str = "unknown",
                 project_key: str | None = None) -> None:
        self.home = home.resolve()
        self.package = package
        self.client = client
        self.project_key = project_key
        self._desk_context: ContextVar[tuple[TaskContext, str] | None] = ContextVar(
            "atr_desk_context", default=None
        )
        with admission_lock(self.home):
            self._initialize(package)

    def _initialize(self, package: str | None) -> None:
        workspace = self.home.parent / (self.home.name + "-empty-workspace")
        workspace.mkdir(parents=True, exist_ok=True)
        self.sandbox = NativeSandbox()
        self.model_error: str | None = None
        try:
            models = load_config(self.home)
        except ATRError as exc:
            self.model_error = exc.code
            models = None
        self.models = models
        self.entries = [*builtins(), *high_roi_builtins()]
        bundled = {id(p) for p, _, _ in self.entries}
        custom = self.home / "native-tools.json"
        if custom.exists():
            for entry in json.loads(custom.read_text(encoding="utf-8")):
                self.entries.append(
                    (
                        Program.model_validate(entry["program"]),
                        [TrustedCase.model_validate(c) for c in entry["cases"]],
                        BehaviorRule.model_validate(entry["call_rule"]),
                    )
                )
        workflow = compact_workflow()
        bundled.add(id(workflow[0]))
        self.entries.append(workflow)
        self.runtime = Runtime(
            home=self.home,
            workspace=workspace,
            sandbox=self.sandbox,
            settings=Settings(
                max_task_cost=models.max_task_cost if models else 0,
                max_total_cost=models.max_total_cost if models else 0,
                max_creations_per_task=max(16, len(self.entries) + 2),
            ),
            environment=self.sandbox.fingerprint(),
            project_key=self.project_key,
        )
        self.rules: dict[str, tuple[str, BehaviorRule]] = {}
        self.package_cases: dict[str, BehaviorRule] | None = None
        setup = self.runtime.control.issue_task(
            scope=ResourceScope(
                tool_actions={p.manifest.id: ["create", "review"]
                              for p, _, _ in self.entries if p is not workflow[0]}
            ),
            max_calls=10000,
            max_creations=max(8, len(self.entries)),
        )
        setup_tasks = [setup]
        try:
            for program, cases, rule in self.entries:
                admission = setup
                if program is not workflow[0]:
                    self.sandbox.approve(program)
                else:
                    admission = self.runtime.control.issue_task(
                        scope=ResourceScope(tool_actions={COMPACT_WORKFLOW: ["create", "review"]}),
                        max_calls=128, max_creations=1,
                    )
                    setup_tasks.append(admission)
                self.runtime.control.approve_program(program, cases=cases)
                try:
                    current, row = self.runtime.registry.program(
                        program.manifest.id, program.manifest.version
                    )
                    expected = program.model_copy(deep=True)
                    expected.manifest.environment = self.sandbox.fingerprint()
                    if canonical(current) != canonical(expected):
                        raise ATRError(
                            "immutable_version", "native bundle changed; register a new version"
                        )
                except ATRError as exc:
                    if exc.code != "not_found":
                        raise
                    active = self.runtime.store.one(
                        "SELECT version FROM active WHERE id=?", (program.manifest.id,)
                    )
                    self.runtime.tool_create(
                        CreateRequest(
                            root_task_id=admission.root_task_id,
                            program=program,
                            base_version=active["version"] if active else None,
                        ),
                        context=admission,
                    )
                    _, row = self.runtime.registry.program(
                        program.manifest.id, program.manifest.version
                    )
                # Only a newly expired, unchanged bundled version can be requalified.
                # Never restore an operator archive, a quarantined version or custom code.
                expired = (
                    id(program) in bundled and row["reviewed"]
                    and self.runtime.lifecycle.expire_if_due(row) is not None
                )
                if expired or (not row["reviewed"] and row["state"] in ("temporary", "persistent")):
                    report = self.runtime.tool_review(
                        program.manifest.id, program.manifest.version, context=admission
                    )
                    if not report.passed:  # type: ignore[union-attr]
                        raise ATRError("native_acceptance", "operator native acceptance failed")
                bound, row = self.runtime.registry.program(
                    program.manifest.id, program.manifest.version
                )
                self.runtime.control.acceptance(bound)
                if row["state"] in ("temporary", "persistent"):
                    self.rules[program.manifest.id] = (program.manifest.version, rule)
            if package:
                from atr.client_install import staged_release

                release = staged_release(self.runtime, package)["release"]
                pinned, row = self.runtime.registry.program(release["tool_id"], release["version"])
                if not row["reviewed"] or row["state"] not in ("temporary", "persistent"):
                    raise ATRError("package_approval", "pinned release is no longer available")
                cases = self.runtime.control.acceptance(pinned)
                self.runtime._replay_dependencies(pinned)
                self.package_cases = {canonical(case.inputs): case.rule for case in cases}
                self.rules = {pinned.manifest.id: (pinned.manifest.version, cases[0].rule)}
            self._process_context = self.runtime.control.issue_task(
                max_calls=512, ttl_seconds=28800, max_creations=0
            )
            self.cooperation = Cooperation(self.runtime, self.context, models, self.search)
        except BaseException:
            self.runtime.close()
            self.sandbox.close()
            raise
        finally:
            if not self.runtime.closed:
                for task in setup_tasks:
                    self.runtime.control.revoke_task(task)

    @property
    def context(self) -> TaskContext:
        desk = self._desk_context.get()
        return desk[0] if desk else self._process_context

    @property
    def in_desk(self) -> bool:
        return self._desk_context.get() is not None

    @contextmanager
    def desk_context(self, task: TaskContext, thread: str) -> Iterator[None]:
        """Only the stdio host binds authenticated, request-local task state."""
        self.runtime.control.authenticate(task)
        token = self._desk_context.set((task, thread))
        try:
            yield
        finally:
            self._desk_context.reset(token)

    def __enter__(self) -> NativeSession:
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()

    def close(self) -> None:
        if not self.runtime.closed:
            self.cooperation.cancel.set()
            try:
                self.runtime.control.revoke_task(self._process_context)
            except ATRError as exc:
                if exc.code != "task_expired":
                    raise
            finally:
                self.runtime.close()
                self.sandbox.close()

    def assist(self, query: str, business_key: str, mode: Mode) -> dict[str, Any]:
        if self.model_error:
            return deferred(self.model_error)
        return self.cooperation.assist(query, business_key, mode)

    def read_candidate(self, candidate_id: str) -> dict[str, Any]:
        return self.cooperation.candidate(candidate_id)

    def _available(self, tool_id: str, version: str) -> Program:
        """Check current authorization even on an idempotent read of an old result."""
        self.runtime.kill_switch.assert_active(
            root_task_id=self.context.root_task_id, release=f"{tool_id}@{version}"
        )
        if self.in_desk:
            current = self.runtime.store.one("SELECT version FROM active WHERE id=?", (tool_id,))
            if (not current or current["version"] != version
                    or tool_id in (*DEV_OPERATIONS, "workflow")):
                raise ATRError("native_not_approved", "Tool pin is no longer active")
        self.runtime.lifecycle.ensure_executable(tool_id, version)
        program, _ = self.runtime.registry.program(tool_id, version)
        self.runtime._trusted_closure(program)
        return program

    def search(
        self, query: str, *, inputs: dict[str, Any] | None = None,
        output_schema: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        self.runtime.control.authenticate(self.context)
        self.runtime.control.consume_call(self.context)
        if not query or len(query) > 4096:
            return []
        matches = self.runtime.registry.search(
            query, limit=3, side_effect="pure", inputs=inputs, output_schema=output_schema,
            tool_versions={tool: entry[0] for tool, entry in self.rules.items()},
            intent_search=True,
        )
        result = []
        for match in matches:
            try:
                program = self._available(match["id"], self.rules[match["id"]][0])
            except ATRError:
                continue
            result.append(
                {
                    "tool_id": match["id"],
                    "version": program.manifest.version,
                    "description": program.manifest.description[:180],
                    "input_schema": program.manifest.input_schema,
                }
            )
        selected = result
        result_record = record(2, "result", {
            "decision": "lookup", "reason": "permission_required" if selected else "no_match",
            "selected": None, "visible_candidates": [
                {"tool_id": item["tool_id"], "version": item["version"]} for item in selected
            ], "extra_search_calls": 1, "extra_model_calls": 0,
        })
        self.runtime.store.emit("native_discovery", self.runtime.clock(),
                                task=self.context.root_task_id, result=result_record)
        return selected

    def _skills(self, deliverable: str, input_kinds: list[str] | None) -> tuple[Catalog, list[Skill]]:
        self.runtime.control.consume_call(self.context)
        catalog, catalog_digest = Catalog.read_cached(self.home)
        if self.package:
            return catalog, []
        catalog.pin(self.runtime.store, catalog_digest=catalog_digest)
        tools = {}
        for tool, (version, _) in self.rules.items():
            try:
                program, row = self.runtime.registry.program(tool, version)
            except ATRError as exc:
                if exc.code == "not_found":
                    continue
                raise
            if row["reviewed"] and row["state"] in ("temporary", "persistent") and (
                self.runtime.registry.compatible(program.manifest, side_effect="pure")
            ):
                tools[tool] = version
        return catalog, catalog.eligible(
            project=self.runtime.project_key, host=self.client,
            deliverable=deliverable, input_kinds=input_kinds, tools=tools,
        )

    def discover_skills(self, query: str, *, deliverable: str, input_kinds: list[str]) -> list[Json]:
        catalog, eligible = self._skills(deliverable, input_kinds)
        return [skill.discovery() for skill in catalog.search(query, eligible)]

    def route_skill(
        self, query: str, business_key: str, *, deliverable: str, input_kinds: list[str],
    ) -> Json:
        KillSwitch(self.runtime.store).assert_active(root_task_id=self.context.root_task_id)
        catalog, eligible = self._skills(deliverable, None)
        supplied = set(input_kinds)
        matches = catalog.search(query, [skill for skill in eligible if supplied.issuperset(skill.requires)])

        def outcome(decision: Route, selected: Skill | None = None, question: str | None = None) -> Json:
            result = {**decision.model_dump(), "version": selected.version if selected else None,
                      "cost_status": "ledger" if decision.model_calls else "no_model_call"}
            if question:
                result["question"] = question
            self.runtime.store.emit("managed_skill_route", self.runtime.clock(),
                                    task=self.context.root_task_id, **result)
            return result

        question = "Which deliverable should this task produce?"
        if deliverable and matches:
            names = ", ".join(skill.public_description or skill.id for skill in matches)
            question = f"Which scope should I use for {deliverable}: {names}?"
        if not matches:
            pending = catalog.search(query, eligible)
            if pending:
                required = ", ".join(sorted(set(pending[0].requires) - supplied))
                return outcome(Route(decision="DEFER", reason="required_input_missing"),
                               question=f"Can you provide the required input ({required})?")
            return outcome(Route(decision="DIRECT", reason="no_eligible_skill"))
        if len(matches) == 1 and (deliverable or query.casefold().strip() in
                                  (matches[0].id, f"{matches[0].id}@{matches[0].version}")):
            return outcome(Route(decision="REUSE", selected=matches[0].id,
                                 reason="single_eligible_skill"), matches[0])
        if not self.models or not self.models.jev or not deliverable:
            return outcome(Route(decision="DEFER", reason="insufficient_routing_context"), question=question)

        local_judge = urlsplit(self.models.jev.endpoint).scheme == "http"
        public = all(skill.public_description for skill in matches)
        if not local_judge and not public:
            return outcome(Route(decision="DEFER", reason="route_fields_not_approved"), question=question)
        try:
            providers = [Provider("jev", self.models.jev)]
        except ATRError:
            return outcome(Route(decision="DEFER", reason="decision_model_unavailable"), question=question)
        if public and self.models.free_skill_route:
            try:
                free = Provider("route-free", ProviderConfig(
                    endpoint="https://ai-gateway.kilo.ai/api/v1/chat/completions",
                    model="kilo-auto/free", api_key_env="KILO_API_KEY", max_cost_usd=0,
                    max_output_tokens=128,
                ))
            except ATRError as exc:
                self.runtime.store.emit("free_skill_router_unavailable", self.runtime.clock(),
                                        task=self.context.root_task_id, reason=exc.code)
            else:
                providers.append(free)
        choice_rows = {f"c{i}": skill for i, skill in enumerate(matches, 1)}
        state: Json = {"mode": "skill", "candidates": [
            {"tool_id": key, "description": skill.public_description,
             "category": skill.category,
             "match_count": sum(term.casefold() in query.casefold() for term in skill.triggers)}
            for key, skill in choice_rows.items()
        ]}
        local_state = {**state, "query": query[:1024], "deliverable": deliverable,
                       "candidates": [
                           {**row, "description": skill.public_description or
                            f"{skill.deliverable}: {', '.join(skill.triggers)}"[:240]}
                           for row, skill in zip(state["candidates"], matches, strict=True)
                       ]} if local_judge else state
        summary = canonical({"payload": state,
                             "query_digest": digest(query),
                             "versions": [[skill.id, skill.version] for skill in matches],
                             "tiers": [provider.config.model for provider in providers]})
        if len(summary) > 4096:
            raise ATRError("invalid_query", "skill route exceeds the approved request budget")
        intent = self.runtime.control.authorize_route(
            self.context, Intent(root_task_id=self.context.root_task_id, summary=summary),
            business_key=business_key,
        )
        decision = self.runtime.control.begin_route(self.context, intent)
        if not decision:
            seconds = min(8, self.runtime.control.authenticate(self.context)["expires"] - time.time())
            decision = self.runtime.router.choose_skill(
                self.context.root_task_id, providers, state,
                {key: skill.id for key, skill in choice_rows.items()},
                decision_state=local_state,
                confidence=self.models.fast_confidence_threshold, seconds=seconds,
                charge_call=lambda: self.runtime.control.consume_call(self.context),
            )
            with self.runtime.store.transaction() as db:
                db.execute("UPDATE route_results SET result=? WHERE operation=?",
                           (canonical(decision), intent.operation_id))
        selected = next((skill for skill in matches if skill.id == decision.selected), None)
        return outcome(decision, selected, question if decision.decision == "DEFER" else None)

    def resolve_skill(
        self, query: str, business_key: str, *, deliverable: str, input_kinds: list[str],
    ) -> Json:
        """Single-round-trip route + pinned load for managed skills."""
        KillSwitch(self.runtime.store).assert_active(root_task_id=self.context.root_task_id)
        route = self.route_skill(
            query, business_key, deliverable=deliverable, input_kinds=input_kinds
        )
        if route["decision"] != "REUSE":
            return route
        loaded = self.load_skill(
            route["selected"], route["version"],
            deliverable=deliverable, input_kinds=input_kinds,
        )
        if not loaded or not loaded.get("body"):
            return {
                "decision": "DEFER",
                "reason": "skill_unavailable",
                "cost_status": route["cost_status"],
            }
        return {
            "decision": "REUSE",
            "id": loaded["id"],
            "version": loaded["version"],
            "body": loaded["body"],
            "references": loaded["references"],
            "cost_status": route["cost_status"],
        }

    def load_skill(self, skill_id: str, version: str, *, deliverable: str, input_kinds: list[str],
                   reference: str | None = None) -> Json | None:
        _, eligible = self._skills(deliverable, input_kinds)
        for skill in eligible:
            if (skill.id, skill.version) != (skill_id, version):
                continue
            content = skill.read(self.home, reference)
            if reference is None:
                return {**skill.discovery(), "body": content, "references": list(skill.references)}
            if content is not None:
                return {"id": skill.id, "version": skill.version, "reference": reference,
                        "content": content}
        return None

    def prepare_figure_source(self, csv_text: str, business_key: str) -> Json:
        """Use the approved pure CSV operation and preserve source literals for a figure."""
        result = self.run("native.csv", {"operation": "parse", "text": csv_text},
                          business_key, version="v1")
        if result["status"] != "succeeded":
            return result
        rows = result["output"]["value"]
        if not rows:
            return {"status": "failed", "error": "empty_figure_source"}
        return {"status": "succeeded", "rows": rows, "columns": list(rows[0]),
                "row_count": len(rows), "run_id": result["run_id"], "version": "v1"}

    def run(self, tool_id: str, inputs: dict[str, Any], business_key: str, *,
            version: str | None = None, receipt_budget_bytes: int | None = None) -> dict[str, Any]:
        try:
            KillSwitch(self.runtime.store).assert_active(root_task_id=self.context.root_task_id)
            authority = self.runtime.control.authenticate(self.context)
            if tool_id not in self.rules:
                raise ATRError(
                    "native_not_approved", "tool is not in the operator native allowlist"
                )
            if len(canonical(inputs).encode("utf-8")) > 131072:
                raise ATRError("input_limit", "native inline input exceeds 128 KiB")
            bound_version, rule = self.rules[tool_id]
            self._available(tool_id, bound_version)
            if version is not None and version != bound_version:
                raise ATRError("native_version_not_approved", "requested version is not pinned")
            if self.package_cases is not None:
                if self.runtime.store.one("SELECT 1 FROM rollout_revoked_packages WHERE package=?", (self.package,)):
                    raise ATRError("package_revoked", "the host revoked this package after a protected regression")
                review = self.package_cases.get(canonical(inputs))
                if version != bound_version or review is None:
                    raise ATRError("package_scope", "pass the pinned version and host-reviewed input")
                rule = review
            compact = tool_id == COMPACT_WORKFLOW
            budget = 960 if receipt_budget_bytes is None else receipt_budget_bytes
            if compact and (type(budget) is not int or not 1 <= budget <= 1600):
                raise ATRError("receipt_budget", "workflow summary requires 1..1600 bytes")
            request = ExecuteRequest(
                root_task_id=self.context.root_task_id,
                mode="tool",
                tool_id=tool_id,
                version=bound_version,
                inputs=inputs,
            )
            approved = self.runtime.control.authorize_operation(
                self.context, request, business_key=business_key, rule=rule
            )
            if compact:
                contract = record(3, "request", {
                    "binding": {
                        "root_task_id": self.context.root_task_id,
                        "authorization_ref": approved.operation_id,
                        "business_key": business_key,
                        "input_ref": approved.operation_id,
                        "scope_ref": self.context.root_task_id,
                        "artifact": {"tool_id": tool_id, "version": bound_version},
                        "deadline": datetime.fromtimestamp(authority["expires"], UTC).isoformat(),
                    },
                    "workflow_manifest_ref": f"{tool_id}@{bound_version}",
                    "expected_effects_ref": "native/pure",
                    "receipt_budget_bytes": budget,
                })
                self.runtime.store.emit("native_workflow_request", self.runtime.clock(),
                                        task=self.context.root_task_id, request=contract)
            result = self.runtime.execute(approved, context=self.context)
            if result.status == "succeeded":
                self._available(tool_id, bound_version)
            if self.package and result.run_id and self.client in ("codex", "claude"):
                with self.runtime.store.transaction() as db:
                    db.execute("INSERT OR IGNORE INTO packaged_client_runs VALUES (?,?,?,?)",
                               (result.run_id, self.package, self.client, self.context.root_task_id))
            response: dict[str, Any] = {
                "run_id": result.run_id,
                "status": result.status,
                "output_trust": "untrusted",
                "error": result.error_code,
            }
            if compact:
                response["receipt"] = self._compact_receipt(result, bound_version, budget)
            elif result.status == "succeeded":
                response["output"] = self.runtime.output(result)
            return response
        except (ATRError, ValueError) as exc:
            return {
                "status": "failed",
                "error": exc.code if isinstance(exc, ATRError) else "invalid_input",
            }

    def workflow_skill(self, stage: Literal["figure", "presentation"], version: str) -> Json | None:
        if stage == "figure":
            return self.load_skill("research.redraw-figure", version,
                                   deliverable="figure", input_kinds=["csv"])
        return self.load_skill("design.defense-slides", version,
                               deliverable="presentation", input_kinds=["verified-figure"])

    def _compact_receipt(self, result: ExecutionResult, version: str, budget: int) -> dict[str, Any]:
        artifact_ref = None
        summary = ""
        unknown = result.error_code == "interrupted_unknown_effects"
        if result.status == "succeeded" and not unknown:
            output = self.runtime.output(result)
            value = {"rows": output["parse"]["value"], "selected": output["select"]["value"]}
            redacted = self.runtime.redactor.data(value)
            data = canonical(redacted).encode("utf-8")
            artifact_ref = self.runtime.store.artifact(
                result.run_id, "compact-output", data, self.runtime.clock(),
            ).ref
            if len(data) <= budget:
                preview = data
            else:
                answer_with_count = canonical({
                    "selected": redacted["selected"],
                    "row_count": len(redacted["rows"]),
                }).encode("utf-8")
                answer_only = canonical({"selected": redacted["selected"]}).encode("utf-8")
                if len(answer_with_count) <= budget:
                    preview = answer_with_count
                elif len(answer_only) <= budget:
                    preview = answer_only
                else:
                    # Selected value itself exceeds budget; keep raw payload in artifact_ref only.
                    preview = canonical({"row_count": len(redacted["rows"])}).encode("utf-8")
            if len(preview) <= budget:
                summary = preview.decode("utf-8")
        return record(3, "result", {
            "run_ref": result.run_id,
            "status": ("unknown_effect" if unknown else "succeeded"
                       if result.status == "succeeded" else "failed"),
            "workflow": {"tool_id": COMPACT_WORKFLOW, "version": version},
            "summary": summary, "summary_bytes": len(summary.encode("utf-8")),
            "artifact_ref": artifact_ref, "effect_status": "unknown" if unknown else "none",
        })

    def read_workflow_output(self, ref: str, *, offset: int = 0, limit: int = 4096) -> dict[str, Any]:
        try:
            self.runtime.control.authenticate(self.context)
            desk = self._desk_context.get()
            prefix = desk[1] + ":" if desk else ""
            owner = self.runtime.store.one(
                """SELECT r.tool_id,r.version FROM artifacts a JOIN runs r ON r.id=a.run_id
                   JOIN operation_authority op ON op.id=r.operation AND op.task=r.task
                   WHERE a.ref=? AND r.task=? AND op.revoked=0 AND
                     (a.name='compact-output' AND r.tool_id=? OR a.name='desk-output' AND ?)
                   AND substr(op.business_key,1,?)=?""",
                (ref, self.context.root_task_id, COMPACT_WORKFLOW, int(bool(desk)), len(prefix), prefix),
            )
            if not owner or self.rules.get(owner["tool_id"], ("",))[0] != owner["version"]:
                raise ATRError("permission_denied", "output must belong to this workflow task")
            self._available(owner["tool_id"], owner["version"])
            return {"status": "succeeded", **self.runtime.read(
                "run_output", context=self.context, ref=ref, offset=offset, limit=limit,
                complete_utf8=True,
            )}
        except ATRError as exc:
            return {"status": "failed", "error": exc.code}


def register(home: Path, entry: dict[str, Any]) -> None:
    """Operator-only command. Registering code grants host-level trust."""
    with admission_lock(home):
        _register(home, entry)


def _register(home: Path, entry: dict[str, Any]) -> None:
    program = Program.model_validate(entry["program"])
    if (program.manifest.id.startswith("native.") or program.manifest.scope != "global"
            or program.manifest.id in (*DEV_OPERATIONS, "workflow")):
        raise ATRError("native_policy", "custom tools need a non-native ID and global scope")
    try:
        validate_namespace(program.manifest.id, "operator")
    except ATRError as exc:
        raise ATRError("native_policy", str(exc)) from exc
    meta_check = screen_metadata(program.manifest.description, field_name="description")
    if not meta_check.safe:
        raise ATRError("native_policy", "tool description failed metadata security screening")
    for field_name, values in (("alias", program.manifest.aliases), ("tag", program.manifest.tags)):
        for item in values:
            if not screen_metadata(item, field_name=field_name).safe:
                raise ATRError("native_policy", f"tool {field_name} failed metadata security screening")
    NativeSandbox(use_pool=False).approve(program)
    ast_check = audit_bundle_files(program.files)
    if not ast_check.allowed:
        raise ATRError(
            "native_policy",
            "custom native tool failed pure-Python AST admission: " + "; ".join(ast_check.findings),
        )
    cases = [TrustedCase.model_validate(case) for case in entry["cases"]]
    if not 1 <= len(cases) <= 64:
        raise ATRError("native_acceptance", "one to 64 independent operator cases required")
    rule = BehaviorRule.model_validate(entry["call_rule"])
    if (
        any(c.rule.expected_changes or c.rule.adapter_calls for c in cases)
        or rule.expected_changes
        or rule.adapter_calls
    ):
        raise ATRError("native_policy", "native tools cannot publish files or call adapters")
    # Validate independently supplied examples before altering the active allowlist.
    runner = NativeSandbox(use_pool=False)
    runner.approve(program)
    try:
        with tempfile.TemporaryDirectory(prefix="atr-native-acceptance-") as temporary:
            for case in cases:
                try:
                    Draft202012Validator(program.manifest.input_schema).validate(case.inputs)
                    outcome = runner.run(
                        SandboxSpec(
                            program.manifest.entrypoint,
                            canonical(case.inputs).encode(),
                            program.sandbox_files(),
                            Path(temporary),
                            program.manifest.permissions,
                            program.manifest.runtime,
                            Policy(),
                            65536,
                        ),
                        threading.Event(),
                    )
                    if outcome.status != "succeeded":
                        raise ValueError("execution failed")
                    Draft202012Validator(program.manifest.output_schema).validate(
                        json.loads(outcome.stdout)
                    )
                    case.rule.validate_output(outcome.stdout)
                except Exception as exc:
                    raise ATRError(
                        "native_acceptance", "operator acceptance failed; allowlist unchanged"
                    ) from exc
    finally:
        runner.close()
    home.mkdir(parents=True, exist_ok=True)
    path = home / "native-tools.json"
    previous = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
    proposed = {
        "program": program.model_dump(mode="json"),
        "cases": [case.model_dump(mode="json") for case in cases],
        "call_rule": rule.model_dump(mode="json"),
    }
    for saved in previous:
        if saved["program"]["manifest"]["id"] == program.manifest.id:
            if canonical(saved) == canonical(proposed):
                return
            if int(program.manifest.version[1:]) <= int(
                saved["program"]["manifest"]["version"][1:]
            ):
                raise ATRError(
                    "immutable_version", "changed native tools require an increased version"
                )
    updated = [
        item for item in previous if item["program"]["manifest"]["id"] != program.manifest.id
    ]
    updated.append(proposed)
    from atr.client_install import write_file

    write_file(path, json.dumps(updated, ensure_ascii=False, indent=2) + "\n")
