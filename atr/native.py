"""Host-owned native sessions; model calls cannot grant execution trust."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

from atr.capability_contract import record
from atr.control.authority import BehaviorRule, ResourceScope, TrustedCase
from atr.errors import ATRError
from atr.model_config import load_config
from atr.model_cooperation import Cooperation, Mode, deferred
from atr.models import CreateRequest, ExecuteRequest, ExecutionResult, Program, Settings, canonical
from atr.native_tools import COMPACT_WORKFLOW, builtins, compact_workflow
from atr.policy import Policy
from atr.runtime.native import NativeSandbox
from atr.runtime.sandbox import SandboxSpec
from atr.service import Runtime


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
    def __init__(self, home: Path, *, package: str | None = None, client: str = "unknown") -> None:
        self.home = home.resolve()
        self.package = package
        self.client = client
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
        self.runtime = Runtime(
            home=self.home,
            workspace=workspace,
            sandbox=self.sandbox,
            settings=Settings(max_task_cost=models.max_task_cost if models else 0,
                              max_total_cost=models.max_total_cost if models else 0),
            environment=self.sandbox.fingerprint(),
        )
        self.entries = builtins()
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
        self.entries.append(workflow)
        self.rules: dict[str, tuple[str, BehaviorRule]] = {}
        self.package_cases: dict[str, BehaviorRule] | None = None
        setup = self.runtime.control.issue_task(
            scope=ResourceScope(
                tool_actions={p.manifest.id: ["create", "review"]
                              for p, _, _ in self.entries if p is not workflow[0]}
            ),
            max_calls=10000,
            max_creations=8,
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
                if not row["reviewed"]:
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
            self.context = self.runtime.control.issue_task(
                max_calls=512, ttl_seconds=28800, max_creations=0
            )
            self.cooperation = Cooperation(self.runtime, self.context, models, self.search)
        except BaseException:
            self.runtime.close()
            raise
        finally:
            if not self.runtime.closed:
                for task in setup_tasks:
                    self.runtime.control.revoke_task(task)

    def __enter__(self) -> NativeSession:
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()

    def close(self) -> None:
        if not self.runtime.closed:
            self.cooperation.cancel.set()
            try:
                self.runtime.control.revoke_task(self.context)
            except ATRError as exc:
                if exc.code != "task_expired":
                    raise
            finally:
                self.runtime.close()

    def assist(self, query: str, business_key: str, mode: Mode) -> dict[str, Any]:
        if self.model_error:
            return deferred(self.model_error)
        return self.cooperation.assist(query, business_key, mode)

    def read_candidate(self, candidate_id: str) -> dict[str, Any]:
        return self.cooperation.candidate(candidate_id)

    def search(
        self, query: str, *, inputs: dict[str, Any] | None = None,
        output_schema: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        self.runtime.control.authenticate(self.context)
        self.runtime.control.consume_call(self.context)
        if not query or len(query) > 4096:
            return []
        matches = self.runtime.registry.search(
            query, limit=10, side_effect="pure", inputs=inputs, output_schema=output_schema,
            tool_versions={tool: entry[0] for tool, entry in self.rules.items()},
        )
        if "csv" in query.casefold():
            matches.sort(key=lambda m: m["id"] != "native.csv")
        result = []
        for match in matches:
            program, _ = self.runtime.registry.program(match["id"], self.rules[match["id"]][0])
            result.append(
                {
                    "tool_id": match["id"],
                    "version": program.manifest.version,
                    "description": program.manifest.description[:180],
                    "input_schema": program.manifest.input_schema,
                }
            )
        selected = result[:3]
        result_record = record(2, "result", {
            "decision": "lookup", "reason": "permission_required" if selected else "no_match",
            "selected": None, "visible_candidates": [
                {"tool_id": item["tool_id"], "version": item["version"]} for item in selected
            ], "extra_search_calls": 1, "extra_model_calls": 0,
        })
        self.runtime.store.emit("native_discovery", self.runtime.clock(),
                                task=self.context.root_task_id, result=result_record)
        return selected

    def run(self, tool_id: str, inputs: dict[str, Any], business_key: str, *,
            version: str | None = None, receipt_budget_bytes: int | None = None) -> dict[str, Any]:
        try:
            authority = self.runtime.control.authenticate(self.context)
            if tool_id not in self.rules:
                raise ATRError(
                    "native_not_approved", "tool is not in the operator native allowlist"
                )
            if len(canonical(inputs).encode("utf-8")) > 131072:
                raise ATRError("input_limit", "native inline input exceeds 128 KiB")
            bound_version, rule = self.rules[tool_id]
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

    def _compact_receipt(self, result: ExecutionResult, version: str, budget: int) -> dict[str, Any]:
        artifact_ref = None
        summary = ""
        unknown = result.error_code == "interrupted_unknown_effects"
        if result.status == "succeeded" and not unknown:
            output = self.runtime.output(result)
            value = {"rows": output["parse"]["value"], "selected": output["select"]["value"]}
            data = canonical(self.runtime.redactor.data(value)).encode("utf-8")
            artifact_ref = self.runtime.store.artifact(
                result.run_id, "compact-output", data, self.runtime.clock(),
            ).ref
            preview = data if len(data) <= budget else canonical({
                "row_count": len(value["rows"]),
            }).encode("utf-8")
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
            if not self.runtime.store.one(
                """SELECT 1 FROM artifacts a JOIN runs r ON r.id=a.run_id
                   WHERE a.ref=? AND a.name='compact-output' AND r.task=? AND r.tool_id=?""",
                (ref, self.context.root_task_id, COMPACT_WORKFLOW),
            ):
                raise ATRError("permission_denied", "output must belong to this workflow task")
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
    if program.manifest.id.startswith("native.") or program.manifest.scope != "global":
        raise ATRError("native_policy", "custom tools need a non-native ID and global scope")
    NativeSandbox().approve(program)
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
    runner = NativeSandbox()
    runner.approve(program)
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
