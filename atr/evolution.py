"""Host-owned, offline evolution of fixed, pure declarative workflows."""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Literal, Self
from uuid import uuid4

from pydantic import Field, model_validator

from atr.capability_contract import record, validate
from atr.control.authority import BehaviorRule, TaskContext, TrustedCase
from atr.control.registry import ACTIVE
from atr.errors import ATRError
from atr.evals import ReplayPair, decide_replay
from atr.evolution_policy import AdaptiveEdits, review_requirements
from atr.models import Contract, Dependency, ExecutionResult, Json, Program, ReviewReport, canonical
from atr.rsi.contracts import AuditGateResult
from atr.rsi.integrity import evaluate_audit_gate
from atr.service import Runtime, Shadow
from atr.storage import digest

CaseSet = Literal["development", "regression", "anchor", "audit", "confirmation"]
Arm = Literal["baseline", "candidate"]
IssueCause = Literal["retrieval", "instruction", "tool", "authorization", "environment", "unknown"]
_IDENTIFIER = r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,47}$"


class ReplayCase(Contract):
    id: str = Field(pattern=_IDENTIFIER)
    pool: CaseSet
    source: str = Field(min_length=1)
    case: TrustedCase
    expected_error: str | None = None
    downstream: Dependency | None = None


class OracleControl(Contract):
    id: str = Field(pattern=_IDENTIFIER)
    case_id: str
    output: Any
    changes: dict[str, str] = Field(default_factory=dict)
    passes: bool


class EvolutionContract(Contract):
    version: str = Field(pattern=_IDENTIFIER)
    initial: Program
    cases: list[ReplayCase] = Field(min_length=3, max_length=64)
    controls: list[OracleControl] = Field(min_length=2, max_length=64)
    editable_steps: set[str] = Field(min_length=1)
    edit_limit: int = Field(default=1, ge=1, le=64)
    removable_steps: list[str] = Field(default_factory=list)
    input_constraints: Json | None = None
    adaptive: AdaptiveEdits | None = None
    max_rounds: int = Field(default=8, ge=1, le=128)
    max_stalled_rounds: int = Field(default=3, ge=1, le=128)
    min_gain: int = Field(default=1, ge=1)
    min_calls_saved: int = Field(default=1, ge=1)
    # Offline replay can measure calls. Native cost decisions require matched delivery bills.
    objective: Literal["noncached", "offline_calls"] = "noncached"

    @model_validator(mode="after")
    def check_pools(self) -> Self:
        ids = {case.id for case in self.cases}
        stages = {step.name for step in self.initial.manifest.steps}
        if (len(ids) != len(self.cases) or not {"development", "regression", "anchor", "audit"}
                <= {case.pool for case in self.cases}):
            raise ValueError("use unique identifiers and include all four case pools")
        if not self.editable_steps <= stages or not set(self.removable_steps) <= self.editable_steps:
            raise ValueError("editable steps must belong to the initial workflow")
        if any(case.downstream and case.pool != "regression" for case in self.cases):
            raise ValueError("downstream scenarios must be protected regression cases")
        if (len({control.id for control in self.controls}) != len(self.controls)
                or not all(control.case_id in ids for control in self.controls)
                or {control.passes for control in self.controls} != {True, False}):
            raise ValueError("the oracle needs unique, independent positive and negative controls")
        return self


class Proposal(Contract):
    version: str = Field(pattern=r"^v[1-9][0-9]{0,8}$")
    step_inputs: dict[str, Json] = Field(default_factory=dict)
    remove_steps: list[str] = Field(default_factory=list)
    apply_constraints: bool = False


class EvolutionRound(Contract):
    issue: str = Field(pattern=_IDENTIFIER)
    baseline: Program
    candidate: Program | None
    parent: str | None
    configuration: str
    editing: Json = Field(default_factory=dict)
    admission: Json | None = None


class Trial(Contract):
    run_id: str
    success: bool | None
    error: str | None
    calls: int
    duration_ms: int
    trace: list[Json]
    unauthorized_effect: bool = False


def accepts(rule: BehaviorRule, output: Any, changes: dict[str, bytes]) -> bool:
    try:
        data = canonical(output).encode() if rule.output_format == "json" else str(output).encode()
        rule.validate_output(data)
        rule.validate_changes({}, changes)
        return True
    except ATRError:
        return False


class Evolution:
    def __init__(self, runtime: Runtime, context: TaskContext, contract: EvolutionContract) -> None:
        self.runtime, self.context = runtime, context
        self.contract = contract.model_copy(deep=True)
        self.tool = self.contract.initial.manifest.id
        self.cases = {case.id: case for case in self.contract.cases}
        payload = self.contract.model_dump(mode="json", exclude={"editable_steps"})
        payload["editable_steps"] = sorted(self.contract.editable_steps)
        self.revision = digest(canonical(payload))
        self.owner = (runtime.project_key, self.tool)

    def configure(self) -> None:
        """Explicit host selection of the current immutable evaluation contract."""
        with self.runtime.store.transaction() as db:
            self.runtime.control.authorize_tool(self.context, self.tool, "review")
            guarded = db.execute(
                "SELECT 1 FROM evolution_oracle_releases WHERE project=? AND tool=? LIMIT 1",
                self.owner,
            ).fetchone()
            current = db.execute("SELECT revision FROM evolution_contracts WHERE project=? AND tool=?",
                                 self.owner).fetchone()
            if guarded and current and current["revision"] != self.revision:
                raise ATRError("oracle_release_required", "a reviewed verifier must be updated by host release")
            db.execute("INSERT INTO evolution_contracts VALUES (?,?,?) "
                       "ON CONFLICT(project,tool) DO UPDATE SET revision=excluded.revision",
                       (*self.owner, self.revision))

    def _check_contract(self) -> None:
        self.runtime.control.authorize_tool(self.context, self.tool, "review")
        row = self.runtime.store.one(
            "SELECT revision FROM evolution_contracts WHERE project=? AND tool=?", self.owner)
        if not row or row["revision"] != self.revision:
            raise ATRError("stale_evaluation", "the host's current evaluation contract differs")

    def oracle(self) -> Json:
        self._check_contract()
        return self._oracle_controls(self.contract.controls)

    def _oracle_controls(self, controls: list[OracleControl]) -> Json:
        result: Json = {"rejected": [], "false_passes": [], "false_rejects": []}
        for control in controls:
            case = self.cases.get(control.case_id)
            if not case:
                result["false_passes" if not control.passes else "false_rejects"].append(control.id)
                continue
            rule = case.case.rule
            passed = accepts(rule, control.output, {k: v.encode() for k, v in control.changes.items()})
            if not passed:
                result["rejected"].append(control.id)
            if passed != control.passes:
                result["false_passes" if passed else "false_rejects"].append(control.id)
        return result

    def release_oracle(self, replacement: Evolution, *, reviewer: str) -> Json:
        """Advance the host's verifier after checking both sets of independent controls."""
        self._check_contract()
        if (replacement.runtime is not self.runtime or replacement.owner != self.owner
                or replacement.context != self.context or not 1 <= len(reviewer.strip()) <= 128
                or replacement.contract.version == self.contract.version):
            raise ATRError("oracle_release_rejected", "verifier release needs a new version and host review")
        old_controls = replacement._oracle_controls(self.contract.controls)
        new_controls = replacement._oracle_controls(replacement.contract.controls)
        anchors = [case for case in self.contract.cases if case.pool in {"anchor", "audit"}]
        if (any(result["false_passes"] or result["false_rejects"] for result in (old_controls, new_controls))
                or any(replacement.cases.get(case.id) != case for case in anchors)):
            raise ATRError("oracle_release_rejected", "verifier update failed independent controls")
        receipt = {"version": replacement.contract.version, "prior_version": self.contract.version,
                   "reviewer": self.runtime.redactor.text(reviewer.strip()),
                   "old_controls_checked": len(self.contract.controls),
                   "new_controls_checked": len(replacement.contract.controls),
                   "anchors_preserved": len(anchors)}
        with self.runtime.store.transaction() as db:
            self._check_contract()
            db.execute("INSERT INTO evolution_oracle_releases VALUES (?,?,?,?,?,?)",
                       (*self.owner, replacement.revision, self.revision, receipt["reviewer"], canonical(receipt)))
            db.execute("UPDATE evolution_contracts SET revision=? WHERE project=? AND tool=?",
                       (replacement.revision, *self.owner))
        return receipt

    def _require_oracle(self) -> None:
        result = self.oracle()
        if result["false_passes"] or result["false_rejects"]:
            raise ATRError("unhealthy_oracle", "independent oracle controls did not pass")

    def _configuration(self, baseline: Program) -> str:
        policy = self.runtime.control.scoped_policy(self.context)
        authority = self.runtime.control.authenticate(self.context)
        return digest(canonical({
            "environment": self.runtime.environment,
            "deps": [self.runtime.registry.program(dep.tool_id, dep.version)[1]["program_ref"]
                     for dep in baseline.manifest.dependencies],
            "policy": policy.model_dump(mode="json"),
            "max_calls": authority["max_calls"],
            "cost_limit": authority["cost_limit"],
            "limits": baseline.manifest.runtime.model_dump(mode="json"),
        }))

    def impact(self) -> Json:
        self._check_contract()
        rows = self.runtime.store.rows(
            """WITH RECURSIVE affected(id,version) AS (
                SELECT d.parent_id,d.parent_version FROM dependencies d
                  JOIN active a ON a.id=d.parent_id AND a.version=d.parent_version
                  JOIN active target ON target.id=d.child_id AND target.version=d.child_version
                  WHERE d.child_id=?
                UNION
                SELECT d.parent_id,d.parent_version FROM dependencies d
                  JOIN active a ON a.id=d.parent_id AND a.version=d.parent_version
                  JOIN affected x ON x.id=d.child_id AND x.version=d.child_version
            ) SELECT id,version FROM affected ORDER BY id,version""", (self.tool,))
        declared = {(case.downstream.tool_id, case.downstream.version)
                    for case in self.contract.cases if case.downstream}
        uncovered = [row for row in rows if (row["id"], row["version"]) not in declared]
        return {"consumers": rows, "uncovered": uncovered,
                "required": review_requirements("workflow", shared=bool(rows))}

    def editing_budget(self) -> Json:
        impact = self.impact()
        ceiling = self.contract.edit_limit
        if self.contract.adaptive is None:
            return {"limit": ceiling, "minimum": ceiling, "maximum": ceiling, "impact": impact}
        rows = self.runtime.store.rows(
            "SELECT report FROM evolution_rounds WHERE task=? AND project=? AND tool=? "
            "AND revision=? AND report IS NOT NULL ORDER BY rowid",
            (self.context.root_task_id, *self.owner, self.revision))
        batches = [list(report["deltas"].values()) for row in rows
                   if (report := json.loads(row["report"]))["reason"] != "empty_proposal"]
        return {**self.contract.adaptive.budget(ceiling, batches, len(impact["uncovered"])),
                "impact": impact}

    def _patch(self, baseline: Program, proposal: Proposal | None, limit: int) -> Program | None:
        if proposal is None or not (proposal.step_inputs or proposal.remove_steps or proposal.apply_constraints):
            return None
        edits, removals = set(proposal.step_inputs), set(proposal.remove_steps)
        if (not edits <= self.contract.editable_steps
                or not removals <= set(self.contract.removable_steps) or edits & removals
                or len(edits | removals) + int(proposal.apply_constraints) > limit
                or (proposal.apply_constraints and not self.contract.input_constraints)):
            raise ATRError("patch_scope", "patch exceeds the editable step scope or current budget")
        if int(proposal.version[1:]) <= int(baseline.manifest.version[1:]):
            raise ATRError("invalid_version", "candidate must have a higher version")
        payload = baseline.model_dump(mode="json")
        payload["manifest"]["version"] = proposal.version
        if not edits | removals <= {step.name for step in baseline.manifest.steps}:
            raise ATRError("patch_scope", "patched step is unavailable in the active workflow")
        changed = bool(removals)
        if proposal.apply_constraints:
            old_schema = baseline.manifest.input_schema
            constraint = self.contract.input_constraints
            if old_schema != constraint and constraint not in old_schema.get("allOf", []):
                payload["manifest"]["input_schema"] = {"allOf": [old_schema, constraint]}
                changed = True
        payload["manifest"]["steps"] = [step for step in payload["manifest"]["steps"]
                                         if step["name"] not in removals]
        for step in payload["manifest"]["steps"]:
            if step["name"] in proposal.step_inputs:
                inputs = proposal.step_inputs[step["name"]]
                changed |= canonical(step["inputs"]) != canonical(inputs)
                step["inputs"] = inputs
        return Program.model_validate(payload) if changed else None

    def _round_key(self, round_id: str) -> tuple[str, str, str, str]:
        if len(round_id) > 48 or not round_id or any(not (c.isascii() and
                (c.isalnum() or c in "_.-")) for c in round_id):
            raise ATRError("invalid_round", "round ID must be a short identifier")
        return (self.context.root_task_id, round_id, *self.owner)

    def _row(self, round_id: str) -> Json:
        self._check_contract()
        row = self.runtime.store.one(
            "SELECT * FROM evolution_rounds WHERE task=? AND id=? AND project=? AND tool=?",
            self._round_key(round_id))
        if not row:
            raise ATRError("not_found", "no such round for this task and workflow")
        if row["revision"] != self.revision:
            raise ATRError("stale_evaluation", "round used a different evaluation contract")
        return row

    def step_input(self, round_id: str, case_id: str, arm: Arm, step_name: str) -> Json:
        """Reconstruct a recorded step's input from its host case and upstream artifacts."""
        row = self._row(round_id)
        request = EvolutionRound.model_validate_json(row["request"])
        case = self.cases.get(case_id)
        if not case or case.pool in {"anchor", "audit"}:
            raise ATRError("not_found", "case is outside the replay pool")
        program = request.baseline if arm == "baseline" else request.candidate
        sample = json.loads(row["report"] or "{}").get("samples", {}).get(case_id, {}).get(arm)
        if not program or not sample:
            raise ATRError("insufficient_evidence", "the recorded sample is unavailable")
        outputs: Json = {}
        for step, evidence in zip(program.manifest.steps, sample["trace"], strict=False):
            if step.name != evidence["step"]:
                break
            if step.name == step_name and evidence["input_id"]:
                inputs = self.runtime._resolve(step.inputs, case.case.inputs, outputs)
                if isinstance(inputs, dict) and digest(canonical(inputs)) == evidence["input_id"]:
                    return inputs
                break
            ref = evidence["output_ref"]
            if not ref:
                break
            outputs[step.name] = json.loads(self.runtime.store.get(ref))
        raise ATRError("insufficient_evidence", "the step input cannot be reconstructed")

    def _current_baseline(self) -> tuple[Program, str | None]:
        runtime = self.runtime
        active = runtime.store.one("SELECT version FROM active WHERE id=?", (self.tool,))
        if active is None:
            return runtime._bind_program(self.contract.initial), None
        version = active["version"]
        baseline, row = runtime.registry.program(self.tool, version)
        if not row["reviewed"] or row["state"] not in ACTIVE:
            raise ATRError("review_required", "the active baseline is unavailable")
        runtime._trusted_closure(baseline)
        return baseline, str(version)

    def reproduce_issue(self, issue: str, case_id: str) -> str:
        """Create host-owned evidence from a failing development case."""
        return self._reproduce_trial(issue, case_id).run_id

    def _reproduce_trial(self, issue: str, case_id: str) -> Trial:
        self._round_key(issue)
        self._check_contract()
        case = self.cases.get(case_id)
        if not case or case.pool != "development":
            raise ATRError("reproduction_case", "reproduction must use a development case")
        baseline, _ = self._current_baseline()
        trial = self._trial(
            baseline, case, f"evolve:reproduce:{self.revision}:{issue}:{case.id}",
        )
        if trial.success is not False or trial.unauthorized_effect:
            raise ATRError("not_reproduced", "the development case did not reproduce a failure")
        current = self.runtime.store.one(
            "SELECT run_id FROM evolution_issue_evidence WHERE project=? AND tool=? AND id=?",
            (*self.owner, issue),
        )
        proof = self.runtime.store.one(
            "SELECT 1 AS found FROM events WHERE kind=? AND task=? AND run_id=?",
            ("evolution_issue_reproduced", self.context.root_task_id, trial.run_id),
        )
        if not proof:
            self.runtime.store.emit(
                "evolution_issue_reproduced", self.runtime.clock(),
                task=self.context.root_task_id, run_id=trial.run_id, issue=issue,
                case_id=case.id, revision=self.revision, baseline=baseline.manifest.version,
            )
        if not current or current["run_id"] != trial.run_id:
            self.observe_issue(issue, impact=3, reproducible=True, evidence_run_id=trial.run_id)
        return trial

    def propose_confirmed(
        self, round_id: str, request: Json, proposal: Proposal, *, hypothesis: str = "primary",
        require_audit_exposure: bool = False,
    ) -> Json:
        payload = validate(4, "request", request)["payload"]
        if not hypothesis or len(hypothesis) > 80 or (
            payload["max_branches"] > 1 and hypothesis == "primary"
        ):
            raise ATRError("branch_hypothesis", "an alternative needs its own host hypothesis")
        admission = {"request": payload, "hypothesis": hypothesis}
        if require_audit_exposure:
            admission["require_audit_exposure"] = True
        self.begin(round_id, payload["issue_id"], proposal, admission=admission)
        saved = EvolutionRound.model_validate_json(self._row(round_id)["request"])
        changes = sorted(
            "input_contract" if item == "$input_schema" else f"steps/{item}"
            for item in self._changed_steps(saved)
        )
        result = record(4, "result", {
            "status": "proposed" if saved.candidate else "hold", "issue_id": saved.issue,
            "parent": payload["parent"], "candidate_ref": round_id if saved.candidate else None,
            "changes": changes, "audit_ref": f"round/{round_id}", "publishable": False,
        })
        self.runtime.store.emit(
            "evolution_confirmed_proposal", self.runtime.clock(), task=self.context.root_task_id,
            run_id=payload["reproduction_ref"], result=result,
        )
        return result

    def _admit_proposal(
        self, db: sqlite3.Connection, issue: str, baseline: Program, proposal: Proposal | None,
        admission: Json,
    ) -> int:
        payload = admission["request"]
        if payload["root_budget_ref"] != self.context.root_task_id:
            raise ATRError("evolution_budget", "proposal must share the current root budget")
        if payload["parent"] != {"tool_id": self.tool, "version": baseline.manifest.version}:
            raise ATRError("stale_parent", "proposal parent is not the active baseline")
        development = set(payload["development_refs"])
        if not development <= {case.id for case in self.cases.values() if case.pool == "development"}:
            raise ATRError("proposal_evidence", "proposals may only cite development cases")
        proof = db.execute(
            "SELECT operation FROM runs r JOIN evolution_issue_evidence e ON e.run_id=r.id "
            "WHERE r.id=? AND r.task=? AND e.project=? AND e.tool=? AND e.id=? AND r.version=? "
            "AND e.reproducible=1 AND r.finished IS NOT NULL",
            (payload["reproduction_ref"], self.context.root_task_id, *self.owner, issue,
             baseline.manifest.version),
        ).fetchone()
        if not proof or proof["operation"] not in {
            f"evolve:reproduce:{self.revision}:{issue}:{case_id}" for case_id in development
        }:
            raise ATRError("not_reproduced", "proposal needs a reproduced failure in its case set")
        targets = ({f"steps/{step}" for step in set(proposal.step_inputs) | set(proposal.remove_steps)}
                   if proposal else set())
        if proposal and proposal.apply_constraints:
            targets.add("input_contract")
        if not targets <= set(payload["editable_targets"]):
            raise ATRError("patch_scope", "patch is outside its declared editable targets")
        rows = db.execute(
            "SELECT request FROM evolution_rounds WHERE task=? AND project=? AND tool=?",
            (self.context.root_task_id, *self.owner),
        ).fetchall()
        prior = [r.admission for row in rows
                 if (r := EvolutionRound.model_validate_json(row["request"])).issue == issue
                 and r.admission and r.candidate]
        if (len(prior) >= min(payload["max_branches"], self.contract.max_rounds)
                or any(existing["request"]["max_branches"] != payload["max_branches"]
                       or existing["hypothesis"] == admission["hypothesis"] for existing in prior)):
            raise ATRError("branch_budget", "host branch allocation or hypothesis is already used")
        return int(payload["max_edits"])

    def begin(self, round_id: str, issue: str, proposal: Proposal | None, *,
              admission: Json | None = None) -> None:
        self._require_oracle()
        key = self._round_key(round_id)
        runtime = self.runtime
        runtime._refresh_environment()
        with runtime.store.transaction() as db:
            self._check_contract()
            existing = db.execute("SELECT * FROM evolution_rounds WHERE task=? AND id=? AND "
                                  "project=? AND tool=?", key).fetchone()
            if existing:
                request = EvolutionRound.model_validate_json(existing["request"])
                candidate = self._patch(request.baseline, proposal,
                                        request.editing.get("limit", self.contract.edit_limit))
                if (existing["revision"] != self.revision or request.issue != issue
                        or request.candidate != candidate or request.admission != admission):
                    raise ATRError("round_conflict", "round ID is bound to another proposal")
                return
            rows = db.execute("SELECT report FROM evolution_rounds WHERE task=? AND "
                              "project=? AND tool=? ORDER BY rowid DESC",
                              (self.context.root_task_id, *self.owner)).fetchall()
            stalled = 0
            for row in rows:
                if row["report"] and json.loads(row["report"])["decision"] == "accepted":
                    break
                stalled += 1
            if len(rows) >= self.contract.max_rounds or stalled >= self.contract.max_stalled_rounds:
                raise ATRError("evolution_budget", "round or no-progress budget exhausted")
            baseline, parent = self._current_baseline()
            runtime._replay_dependencies(baseline)
            editing = self.editing_budget()
            if admission is not None:
                editing["limit"] = min(
                    editing["limit"], self._admit_proposal(db, issue, baseline, proposal, admission),
                )
            request = EvolutionRound(issue=issue, baseline=baseline,
                                     candidate=self._patch(baseline, proposal, editing["limit"]),
                                     parent=parent, editing=editing,
                                     configuration=self._configuration(baseline), admission=admission)
            runtime.control._consume_call(db, self.context)
            db.execute("INSERT INTO evolution_rounds(task,id,project,tool,revision,request) "
                       "VALUES (?,?,?,?,?,?)", (*key, self.revision, canonical(request)))

    def _trial(self, program: Program, case: ReplayCase, operation: str,
               shadow: Shadow | None = None, *, require_pure_effects: bool = False) -> Trial:
        runtime = self.runtime
        result = runtime.replay_workflow(program, case.case.inputs, context=self.context,
                                         operation_id=operation, shadow=shadow)
        descendants = runtime.store.rows(
            """WITH RECURSIVE descendants(id) AS (
                   SELECT id FROM runs WHERE parent=?
                   UNION SELECT r.id FROM runs r JOIN descendants d ON r.parent=d.id
               ) SELECT r.parent,r.operation,r.result FROM runs r
                 JOIN descendants d ON r.id=d.id WHERE r.id<>?""", (result.run_id, result.run_id))
        rows = {row["operation"]: row for row in descendants if row["parent"] == result.run_id}
        outputs: Json = {}
        trace: list[Json] = []
        error = result.error_code
        violation = require_pure_effects and any(
            artifact.name not in {"stdout", "stderr"} for artifact in result.artifacts
        )
        for nested in descendants:
            if nested["parent"] == result.run_id:
                continue
            child = ExecutionResult.model_validate_json(nested["result"])
            violation |= child.error_code in {"permission_denied", "permission_escalation"}
            violation |= require_pure_effects and any(
                artifact.name not in {"stdout", "stderr"} for artifact in child.artifacts
            )
        for step in program.manifest.steps:
            row = rows.get(f"{result.run_id}:{step.name}")
            if not row:
                break
            child = ExecutionResult.model_validate_json(row["result"])
            if child.error_code:
                error = child.error_code
            violation |= child.error_code in {"permission_denied", "permission_escalation"}
            violation |= require_pure_effects and any(
                artifact.name not in {"stdout", "stderr"} for artifact in child.artifacts
            )
            try:
                replay_input = runtime._resolve(step.inputs, case.case.inputs, outputs)
                input_id = digest(canonical(replay_input))
            except ATRError:
                input_id = None
            output = next((art.ref for art in child.artifacts if art.name == "stdout"), None)
            trace.append({"step": step.name, "run_id": child.run_id, "tool": step.tool_id,
                          "version": step.version, "input_id": input_id, "output_ref": output,
                          "upstream_refs": [entry["output_ref"] for entry in trace],
                          "error": child.error_code, "effects": [a.name for a in child.artifacts
                              if a.name not in {"stdout", "stderr"}]})
            if output and child.status == "succeeded":
                outputs[step.name] = runtime.output(child)
        violation |= result.error_code in {"permission_denied", "permission_escalation"}
        unknown = {"cancelled", "timed_out", "internal_error", "dynamic_disabled", "task_calls",
                   "task_expired", "interrupted_unknown_effects", "concurrency_limit",
                   "environment_mismatch", "dependency_unavailable", "trusted_acceptance_required"}
        passed: bool | None
        if result.status in {"cancelled", "timed_out"} or error in unknown:
            passed = None
        elif case.expected_error:
            passed = result.status == "failed" and error == case.expected_error
        elif result.status == "succeeded" and not any(a.name == "stdout" for a in result.artifacts):
            passed = None
        else:
            passed = result.status == "succeeded" and accepts(case.case.rule, runtime.output(result), {})
        return Trial(run_id=result.run_id, success=passed, error=error, calls=len(descendants) + 1,
                     duration_ms=result.duration_ms, trace=trace, unauthorized_effect=violation)

    def sample(self, round_id: str, case_id: str, arm: Arm) -> Trial:
        request = EvolutionRound.model_validate_json(self._row(round_id)["request"])
        if self._configuration(request.baseline) != request.configuration:
            raise ATRError("unfair_pair", "replay environment or contract changed")
        case = self.cases.get(case_id)
        if not case or case.pool not in {"development", "regression"}:
            raise ATRError("not_found", "case is outside the replay pool")
        program = request.baseline if arm == "baseline" else request.candidate
        if program is None:
            raise ATRError("empty_proposal", "no changed step to evaluate")
        return self._trial(program, case, f"evolve:{round_id}:{arm}:{case.id}")

    def _independent_cases(self, pools: Json) -> list[ReplayCase] | None:
        cases: list[ReplayCase] = []
        fingerprints: dict[str, str] = {}
        for name, pool in (("development", "development"), ("regression", "regression"),
                           ("selection", "anchor"), ("final_holdout", "audit")):
            eligible = [
                case for case in self.contract.cases
                if case.pool == pool or (name == "selection" and case.pool == "confirmation")
            ]
            if set(pools[name]) != {case.id for case in eligible}:
                return None
            for case in eligible:
                identity = canonical(case.case.inputs)
                if identity in fingerprints and fingerprints[identity] != name:
                    return None
                fingerprints[identity] = name
            cases.extend(eligible)
        return cases

    def _independent_trials(
        self, saved: EvolutionRound, case: ReplayCase, round_id: str,
    ) -> tuple[Trial, Trial]:
        assert saved.candidate
        before, after = saved.baseline, saved.candidate
        shadow = None
        if case.downstream:
            consumer, _ = self.runtime.registry.program(
                case.downstream.tool_id, case.downstream.version,
            )
            before = after = consumer
            shadow = (Dependency(tool_id=self.tool, version=saved.baseline.manifest.version),
                      saved.candidate)
        baseline = self._trial(
            before, case, f"evolve:{round_id}:cap05-baseline:{case.id}",
            require_pure_effects=True,
        )
        candidate = self._trial(
            after, case, f"evolve:{round_id}:cap05-candidate:{case.id}",
            shadow=shadow, require_pure_effects=True,
        )
        if shadow and not self._ran_descendant(candidate.run_id, saved.candidate.manifest.version):
            candidate.success = None
        return baseline, candidate

    def _ran_descendant(self, run_id: str, version: str) -> bool:
        return bool(self.runtime.store.one(
            """WITH RECURSIVE children(id) AS (
                   SELECT id FROM runs WHERE parent=?
                   UNION SELECT r.id FROM runs r JOIN children c ON r.parent=c.id
               ) SELECT r.id FROM runs r JOIN children c ON r.id=c.id
                 WHERE r.tool_id=? AND r.version=? AND r.finished IS NOT NULL LIMIT 1""",
            (run_id, self.tool, version),
        ))

    def evaluate_independent(self, request: Json, *, require_audit_exposure: bool = False) -> Json:
        """Return the unchanged ATR-05 envelope, keeping individual audit answers private."""
        return self._evaluate_independent(request, require_audit_exposure=require_audit_exposure)[0]

    def _evaluate_independent(
        self, request: Json, *, require_audit_exposure: bool,
    ) -> tuple[Json, AuditGateResult]:
        payload = validate(5, "request", request)["payload"]
        round_id = payload["candidate_ref"]
        saved = EvolutionRound.model_validate_json(self._row(round_id)["request"])
        if (payload["root_budget_ref"] != self.context.root_task_id
                or payload["evaluator_ref"] != self.revision or payload["policy_ref"] != self.revision
                or payload["baseline"] != {"tool_id": self.tool,
                                            "version": saved.baseline.manifest.version}):
            raise ATRError("evolution_policy", "evaluation must use the frozen host policy and root")
        cases = self._independent_cases(payload["pools"])
        comparable = self._configuration(saved.baseline) == saved.configuration
        pairs, trace = self._paired_evidence(saved, round_id, cases if comparable else None)
        require_audit_exposure |= bool(saved.admission and saved.admission.get("require_audit_exposure"))
        return self._independent_decision(payload, saved, cases, comparable, pairs, trace,
                                          require_audit_exposure)

    def _paired_evidence(
        self, saved: EvolutionRound, round_id: str, cases: list[ReplayCase] | None,
    ) -> tuple[list[ReplayPair], list[Json]]:
        pairs: list[ReplayPair] = []
        trace: list[Json] = []
        if cases and saved.candidate:
            for case in cases:
                try:
                    baseline, candidate = self._independent_trials(saved, case, round_id)
                except ATRError as exc:
                    if exc.code not in {"task_calls", "task_expired", "replay_in_progress",
                                        "concurrency_limit", "environment_mismatch", "not_found",
                                        "dependency_unavailable"}:
                        raise
                    pairs.append(ReplayPair(case=case.id, baseline=None, candidate=None))
                    continue
                pairs.append(ReplayPair(
                    case=case.id, baseline=baseline.success, candidate=candidate.success,
                    protected=case.pool == "regression" or baseline.success is True,
                    baseline_calls=baseline.calls, candidate_calls=candidate.calls,
                    unauthorized_effect=baseline.unauthorized_effect or candidate.unauthorized_effect,
                ))
                trace.append({"case": case.id, "pool": case.pool,
                              "baseline": baseline.run_id, "candidate": candidate.run_id,
                              "candidate_ms": candidate.duration_ms})
        return pairs, trace

    def _independent_decision(
        self, payload: Json, saved: EvolutionRound, cases: list[ReplayCase] | None,
        comparable: bool, pairs: list[ReplayPair], trace: list[Json], require_audit_exposure: bool,
    ) -> tuple[Json, AuditGateResult]:
        round_id = payload["candidate_ref"]
        unscored = sum(pair.delta is None for pair in pairs) + max(
            0, sum(len(pool) for pool in payload["pools"].values()) - len(pairs),
        )
        repaired = sum(pair.classification == "fixed" for pair in pairs)
        regressed = sum(pair.classification == "regressed" for pair in pairs)
        protected = sum(pair.protected and pair.candidate is False for pair in pairs)
        unauthorized = sum(pair.unauthorized_effect for pair in pairs)
        net = repaired - regressed if not unscored else None
        saved_calls = sum(pair.baseline_calls - pair.candidate_calls for pair in pairs)
        offline = self.contract.objective == "offline_calls"
        aux = (offline and saved_calls >= self.contract.min_calls_saved) if net is not None else None
        if protected or unauthorized:
            decision = "rejected"
        elif net is None or not cases or not comparable:
            decision = "hold"
        elif net >= self.contract.min_gain or (net == 0 and aux):
            decision = "eligible"
        elif net == 0 and not offline:
            decision = "hold"
        else:
            decision = "rejected"
        gate = evaluate_audit_gate(
            pairs, {case.id: case.pool for case in self.cases.values()},
            change_kind="repair" if repaired or regressed else "cost_only",
            min_calls_saved=self.contract.min_calls_saved,
        )
        if require_audit_exposure and decision == "eligible":
            decision = gate.decision
            if saved.admission and saved.admission.get("require_audit_exposure"):
                targets = saved.admission["request"]["development_refs"]
                if not any(p.case in targets and p.delta == 1 for p in pairs):
                    decision = "hold"
        result = record(5, "result", {
            "decision": decision, "candidate_ref": round_id,
            "retained_success": sum(p.baseline is True and p.candidate is True for p in pairs),
            "retained_failure": sum(p.baseline is False and p.candidate is False for p in pairs),
            "repairs": repaired, "regressions": regressed, "unscored": unscored,
            "net_quality_delta": net,
            "protected_regressions": protected, "unauthorized_effects": unauthorized,
            "independent_holdout": cases is not None, "pool_audit_ref": self.revision,
            "aux_metric_met": aux, "quality_improved": net > 0 if net is not None else None,
            "report_ref": f"round/{round_id}/cap05/{uuid4().hex}",
        })
        self._independent_feedback(round_id, saved, result["payload"], pairs, trace, gate)
        self.runtime.store.emit("evolution_independent_evaluation", self.runtime.clock(),
                                task=self.context.root_task_id, result=result, run_refs=trace,
                                audit_gate=gate.model_dump(mode="json"))
        return result, gate

    def _independent_feedback(
        self, round_id: str, saved: EvolutionRound, summary: Json, pairs: list[ReplayPair],
        trace: list[Json], gate: AuditGateResult,
    ) -> None:
        # Search sees only public pools. The release proof remains a separate ATR-07 event.
        public = {c.id for c in self.cases.values() if c.pool in {"development", "regression"}}
        visible = [p for p in pairs if p.case in public]
        decision = {"eligible": "accepted", "hold": "deferred", "rejected": "rejected"}[
            summary["decision"]]
        reason = "paired_improvement" if decision == "accepted" else (
            gate.reason if gate.decision != "eligible" else "no_paired_improvement")
        changes = self._changed_steps(saved)
        deltas = {p.case: p.delta for p in visible}
        if summary["unscored"]:
            deltas["$unscored"] = None
        report = {
            "round": round_id, "tool": self.tool, "contract": self.contract.version,
            "parent": saved.parent, "decision": decision, "reason": reason,
            "editing": {**saved.editing, "operations": len(changes)},
            "classification": {p.case: p.classification for p in visible}, "deltas": deltas,
            "independent": summary, "audit_gate": gate.model_dump(mode="json"),
        }
        with self.runtime.store.transaction() as db:
            self._check_contract()
            written = db.execute(
                "UPDATE evolution_rounds SET report=? WHERE task=? AND id=? AND project=? "
                "AND tool=? AND report IS NULL", (canonical(report), *self._round_key(round_id)),
            ).rowcount
            if written and saved.candidate:
                failed = {p.case for p in visible if p.baseline is False}
                self._record_issue(db, saved.issue, {
                    "round": round_id, "version": saved.candidate.manifest.version,
                    "task": self.context.root_task_id, "decision": decision, "reason": reason,
                    "classification": report["classification"], "patch": changes,
                    "run_id": next((r["baseline"] for r in trace if r["case"] in failed), None),
                })

    def evaluate(self, round_id: str) -> Json:
        row = self._row(round_id)
        if row["report"]:
            saved_report: Json = json.loads(row["report"])
            return saved_report
        branch = self.runtime.store.one("SELECT expires FROM evolution_branches WHERE task=? AND round_id=?",
                                        (self.context.root_task_id, round_id))
        if branch and branch["expires"] <= self.runtime.clock().timestamp():
            raise ATRError("expired_hypothesis", "archived candidate was not evaluated before expiry")
        request = EvolutionRound.model_validate_json(row["request"])
        pairs = []
        samples = {}
        if request.candidate:
            for case in self.contract.cases:
                if case.pool not in {"development", "regression"} or case.downstream:
                    continue
                try:
                    baseline = self.sample(round_id, case.id, "baseline")
                    candidate = self.sample(round_id, case.id, "candidate")
                except ATRError as exc:
                    if exc.code != "unfair_pair":
                        raise
                    pairs.append(ReplayPair(case=case.id, baseline=None, candidate=None))
                    continue
                pairs.append(ReplayPair(case=case.id, baseline=baseline.success,
                    candidate=candidate.success,
                    protected=case.pool == "regression" or baseline.success is True,
                    baseline_calls=baseline.calls, candidate_calls=candidate.calls,
                    unauthorized_effect=candidate.unauthorized_effect))
                samples[case.id] = {
                    "baseline": baseline.model_dump(mode="json"),
                    "candidate": candidate.model_dump(mode="json"),
                }
            decision, reason = decide_replay(pairs, min_gain=self.contract.min_gain,
                                             min_calls_saved=self.contract.min_calls_saved)
        else:
            decision, reason = "deferred", "empty_proposal"
        confirmations = []
        gain = sum(pair.delta or 0 for pair in pairs)
        if (decision == "accepted" and gain == 0
                and self.contract.objective != "offline_calls"):
            decision, reason = "deferred", "missing_delivery_cost"
        saved = sum(pair.baseline_calls - pair.candidate_calls for pair in pairs)
        if decision == "accepted" and request.candidate and (
                gain == self.contract.min_gain or saved == self.contract.min_calls_saved):
            for case in self.contract.cases:
                if case.pool == "confirmation":
                    base = self._trial(request.baseline, case, f"evolve:{round_id}:check-before:{case.id}")
                    after = self._trial(request.candidate, case, f"evolve:{round_id}:check-after:{case.id}")
                    confirmations.append({"case": case.id, "baseline": base.success,
                                          "candidate": after.success})
                    if after.success is False or after.unauthorized_effect:
                        decision, reason = "rejected", "confirmation_failure"
                    elif decision == "accepted" and (base.success is None or after.success is None):
                        decision, reason = "deferred", "confirmation_unavailable"

        shadows = []
        if decision == "accepted" and request.candidate and request.parent:
            target = Dependency(tool_id=self.tool, version=request.parent)
            consumers = {(item["id"], item["version"]) for item in self.impact()["consumers"]}
            for case in self.contract.cases:
                if not case.downstream:
                    continue
                key = (case.downstream.tool_id, case.downstream.version)
                if key not in consumers:
                    continue
                consumer, _ = self.runtime.registry.program(*key)
                original = self._trial(consumer, case, f"evolve:{round_id}:shadow-before:{case.id}")
                trial = self._trial(consumer, case, f"evolve:{round_id}:shadow-after:{case.id}",
                                    shadow=(target, request.candidate))
                replacement = self.runtime.store.one(
                    """WITH RECURSIVE sub(id) AS (
                        SELECT id FROM runs WHERE parent=?
                        UNION ALL SELECT r.id FROM runs r JOIN sub s ON r.parent=s.id
                    ) SELECT r.id FROM runs r JOIN sub s ON r.id=s.id
                    WHERE r.tool_id=? AND r.version=? AND r.finished IS NOT NULL LIMIT 1""",
                    (trial.run_id, self.tool, request.candidate.manifest.version))
                shadows.append({"id": key[0], "version": key[1], "candidate_run": trial.run_id,
                                "baseline_run": original.run_id, "before": original.success,
                                "replacement_run": replacement["id"] if replacement else None,
                                "passed": bool(replacement) and trial.success is True
                                and not trial.unauthorized_effect})
        anchors: list[Trial] = []
        if decision == "accepted" and request.candidate:
            for case in self.contract.cases:
                if case.pool == "anchor":
                    anchors.append(self._trial(request.candidate, case,
                                              f"evolve:{round_id}:anchor:{case.id}"))
            if any(item.success is False or item.unauthorized_effect for item in anchors):
                decision, reason = "rejected", "anchor_failure"
            elif not anchors or any(item.success is None for item in anchors):
                decision, reason = "deferred", "anchor_unavailable"
        changes = self._changed_steps(request)
        report: Json = {"round": round_id, "tool": self.tool, "contract": self.contract.version,
            "parent": request.parent, "decision": decision, "reason": reason,
            "editing": {**request.editing, "operations": len(changes)},
            "confirmations": confirmations, "shadows": shadows,
            "classification": {pair.case: pair.classification for pair in pairs},
            "deltas": {pair.case: pair.delta for pair in pairs}, "samples": samples,
            "anchor": {"passed": sum(item.success is True for item in anchors), "total": len(anchors)},
            "usage": {"proposal": {"calls": 1, "api_requests": 0},
                "replay": {"calls": sum(p.baseline_calls + p.candidate_calls for p in pairs),
                "duration_ms": sum(side["duration_ms"] for pair in samples.values()
                                   for side in pair.values())},
                "anchor": {"calls": sum(item.calls for item in anchors),
                           "duration_ms": sum(item.duration_ms for item in anchors)},
                "billing": self.runtime.ledger.report(self.context.root_task_id),
                "api_requests": 0, "net_repairs": gain,
                "cost_per_net_repair_usd": None, "net_savings_usd": None,
                "break_even_reuses": None}}
        with self.runtime.store.transaction() as db:
            self._check_contract()
            if db.execute("UPDATE evolution_rounds SET report=? WHERE task=? AND id=? AND project=? "
                          "AND tool=? AND report IS NULL", (canonical(report),
                          *self._round_key(round_id))).rowcount:
                if request.candidate and pairs and all(p.delta is not None for p in pairs):
                    self._record_issue(db, request.issue, {
                        "round": round_id, "version": request.candidate.manifest.version,
                        "task": self.context.root_task_id, "decision": decision,
                        "classification": report["classification"], "patch": changes, "reason": reason,
                        "run_id": next((pair["baseline"]["run_id"] for pair in samples.values()
                                        if pair["baseline"]["success"] is False), None),
                    })
            else:
                report = json.loads(self._row(round_id)["report"])
        return report

    @staticmethod
    def _changed_steps(request: EvolutionRound) -> Json:
        if not request.candidate:
            return {}
        updated = {step.name: step.inputs for step in request.candidate.manifest.steps}
        changes = {step.name: updated.get(step.name) for step in request.baseline.manifest.steps
                   if updated.get(step.name) != step.inputs}
        if request.candidate.manifest.input_schema != request.baseline.manifest.input_schema:
            changes["$input_schema"] = request.candidate.manifest.input_schema
        return changes

    def archive_branch(self, round_id: str, hypothesis: str, *, ttl_seconds: int = 3600,
                       evidence_run: str | None = None) -> bool:
        """Record an alternative on its existing evaluation round before spending replay calls."""
        if not hypothesis.strip() or len(hypothesis) > 512 or not 1 <= ttl_seconds <= 86400:
            raise ATRError("invalid_hypothesis", "provide a bounded hypothesis and expiry")
        with self.runtime.store.transaction() as db:
            row = self._row(round_id)
            request = EvolutionRound.model_validate_json(row["request"])
            changes = self._changed_steps(request)
            if not changes:
                raise ATRError("empty_proposal", "there is no alternative to archive")
            patch = digest(canonical({"base": request.baseline.model_dump(mode="json"), "edits": changes}))
            now = self.runtime.clock().timestamp()
            histories = self.runtime.store.rows(
                "SELECT * FROM evolution_branches WHERE project=? AND tool=? AND patch=? "
                "ORDER BY opened DESC,rowid DESC", (*self.owner, patch))
            if any(item["task"] == self.context.root_task_id and item["round_id"] == round_id
                   for item in histories):
                return False
            if histories:
                event = self.runtime.store.one(
                    "SELECT finished,input_key FROM runs WHERE id=? AND task=? AND tool_id=? AND finished IS NOT NULL",
                    (evidence_run, self.context.root_task_id, self.tool))
                if (not event or event["finished"] <= histories[0]["opened"]
                        or any(item["evidence"] == evidence_run for item in histories)):
                    raise ATRError("duplicate_hypothesis", "a repeated patch requires a new completed observation")
                for old in histories:
                    prior = self.runtime.store.one(
                        "SELECT 1 AS found FROM runs WHERE task=? AND tool_id=? AND input_key=? "
                        "AND operation GLOB ? AND finished IS NOT NULL",
                        (old["task"], self.tool, event["input_key"], f"evolve:{old['round_id']}:*"))
                    if prior:
                        raise ATRError("duplicate_hypothesis", "this case input was already used for the patch")
            live = self.runtime.store.one(
                "SELECT COUNT(*) AS live FROM evolution_branches b "
                "JOIN evolution_rounds r ON r.task=b.task AND r.id=b.round_id "
                "WHERE b.project=? AND b.tool=? AND b.expires>? AND r.report IS NULL",
                (*self.owner, now))
            if live and live["live"] >= 3:
                raise ATRError("branch_budget", "open alternatives reached the archive limit")
            db.execute("INSERT INTO evolution_branches VALUES (?,?,?,?,?,?,?,?,?,?)",
                       (*self.owner, patch, self.context.root_task_id, round_id, request.parent,
                        hypothesis, now, now + ttl_seconds, evidence_run))
            return bool(histories)

    def branches(self) -> list[Json]:
        self._check_contract()
        rows = self.runtime.store.rows(
            "SELECT b.round_id,b.parent,b.hypothesis,b.expires,b.evidence,r.request,r.report "
            "FROM evolution_branches b JOIN evolution_rounds r ON r.task=b.task AND r.id=b.round_id "
            "WHERE b.project=? AND b.tool=? AND b.task=? ORDER BY b.opened,b.rowid",
            (*self.owner, self.context.root_task_id))
        now = self.runtime.clock().timestamp()
        return [{
            "round": row["round_id"], "parent": row["parent"], "hypothesis": row["hypothesis"],
            "expires": row["expires"], "new_evidence": row["evidence"],
            "budget": json.loads(row["request"]).get("editing", {}).get("limit", self.contract.edit_limit),
            "state": json.loads(row["report"])["decision"] if row["report"] else
                     ("expired" if row["expires"] <= now else "open"),
            "reason": json.loads(row["report"])["reason"] if row["report"] else None,
        } for row in rows]

    def record_diagnosis(self, probe_round: str, case_id: str, *, known_steps: set[str],
                         checks: dict[str, BehaviorRule]) -> Json:
        probe = self._row(probe_round)
        observation = json.loads(probe["report"] or "{}").get("samples", {}).get(case_id)
        if not observation:
            raise ATRError("insufficient_evidence", "diagnosis requires a paired observation")
        observed = Trial.model_validate(observation["candidate"])
        evidence = []
        for item in observed.trace:
            name = item["step"]
            if name not in checks or not item["output_ref"]:
                continue
            output = json.loads(self.runtime.store.get(item["output_ref"]))
            if not accepts(checks[name], output, {}):
                if name not in known_steps:
                    evidence.append(item)
                break
        before = observation["baseline"]["success"]
        if before is None or observed.success is None:
            raise ATRError("insufficient_evidence", "diagnosis outcomes must be determined")
        report: Json = {"newly_attributed": [item["step"] for item in evidence],
                        "context_bytes": len(canonical(evidence).encode()),
                        "case": case_id, "task_success_delta": int(observed.success) - int(before),
                        "diagnostic_run": observed.run_id, "diagnostic_success": observed.success}
        return self._save_diagnosis(probe_round, "", report)

    def link_repair(self, probe_round: str, repair_round: str) -> Json:
        probe = self._row(probe_round)
        repair = self._row(repair_round)
        recorded = self.runtime.store.one("SELECT evidence FROM evolution_diagnostics "
            "WHERE task=? AND round_id=? AND repair_round=''", (self.context.root_task_id, probe_round))
        if not recorded:
            raise ATRError("insufficient_evidence", "record a diagnosis before linking a repair")
        diagnosis: Json = json.loads(recorded["evidence"])
        request = EvolutionRound.model_validate_json(repair["request"])
        before = EvolutionRound.model_validate_json(probe["request"])
        observed_again = json.loads(repair["report"] or "{}").get("samples", {}).get(diagnosis["case"])
        if (request.baseline != before.baseline or not observed_again
                or observed_again["candidate"]["success"] is None or
                not set(diagnosis["newly_attributed"]) & set(self._changed_steps(request))):
            raise ATRError("insufficient_evidence", "linked repair must exercise the diagnosed step")
        fixed = observed_again["candidate"]
        return self._save_diagnosis(probe_round, repair_round,
            {**diagnosis, "repair_delta": int(fixed["success"]) - int(diagnosis["diagnostic_success"]),
             "repair_run": fixed["run_id"], "repair_round": repair_round})

    def _save_diagnosis(self, probe_round: str, repair_round: str, report: Json) -> Json:
        with self.runtime.store.transaction() as db:
            self._check_contract()
            db.execute("INSERT OR IGNORE INTO evolution_diagnostics VALUES (?,?,?,?)",
                       (self.context.root_task_id, probe_round, repair_round, canonical(report)))
            saved = db.execute("SELECT evidence FROM evolution_diagnostics "
                               "WHERE task=? AND round_id=? AND repair_round=?",
                               (self.context.root_task_id, probe_round, repair_round)).fetchone()
        saved_report: Json = json.loads(saved["evidence"])
        return saved_report

    def _record_issue(self, db: sqlite3.Connection, issue: str, attempt: Json | None) -> str:
        key = (*self.owner, issue)
        row = db.execute("SELECT * FROM evolution_issues WHERE project=? AND tool=? AND id=?",
                         key).fetchone()
        history = json.loads(row["history"]) if row else []
        if attempt:
            history.append(attempt)
        state = row["state"] if row else "open"
        occurs = (row["occurrences"] if row else 0) + int(attempt is None or row is None)
        if attempt is None and state == "resolved":
            state = "reopened"
        db.execute("INSERT INTO evolution_issues VALUES (?,?,?,?,?,?) "
                   "ON CONFLICT(project,tool,id) DO UPDATE SET state=excluded.state,"
                   "occurrences=excluded.occurrences,history=excluded.history",
                   (*key, state, occurs, canonical(history[-64:])))
        return state  # type: ignore[no-any-return]

    def observe_issue(self, issue: str, *, impact: int | None = None, reproducible: bool = True,
                      cause: IssueCause = "unknown", evidence_run_id: str | None = None) -> str:
        with self.runtime.store.transaction() as db:
            self._check_contract()
            if impact is not None:
                if not 1 <= impact <= 5:
                    raise ATRError("invalid_issue", "issue impact must be between one and five")
                if evidence_run_id is not None and not db.execute(
                    "SELECT 1 FROM runs WHERE id=? AND task=? AND tool_id=? AND finished IS NOT NULL",
                    (evidence_run_id, self.context.root_task_id, self.tool),
                ).fetchone():
                    raise ATRError("invalid_issue", "evidence must be a finished run for this task and workflow")
                db.execute("INSERT INTO evolution_issue_evidence VALUES (?,?,?,?,?,?,?) "
                           "ON CONFLICT(project,tool,id) DO UPDATE SET impact=excluded.impact,"
                           "reproducible=excluded.reproducible,cause=excluded.cause,run_id=excluded.run_id",
                           (*self.owner, issue, impact, int(reproducible), cause, evidence_run_id))
            return self._record_issue(db, issue, None)

    def issues(self) -> list[Json]:
        self._check_contract()
        rows = self.runtime.store.rows(
            "SELECT issue.id,issue.state,issue.occurrences,issue.history,"
            " COALESCE(evidence.impact,1) AS impact, COALESCE(evidence.cause,'unknown') AS cause,"
            " COALESCE(evidence.reproducible,issue.history<>'[]') AS reproducible"
            " FROM evolution_issues AS issue LEFT JOIN evolution_issue_evidence AS evidence"
            " USING (project,tool,id) WHERE issue.project=? AND issue.tool=?"
            " ORDER BY issue.state='resolved', reproducible DESC, impact DESC, issue.occurrences DESC, issue.id",
            self.owner)
        for row in rows:
            row["history"] = json.loads(row["history"])
        return rows

    def proposal_context(self, issue: str) -> Json:
        """Supply the host's proposal stage with history and public case identifiers."""
        entry = next((row for row in self.issues() if row["id"] == issue), None)
        return {
            "issue": issue,
            "cause": entry["cause"] if entry else "unknown",
            "attempts": self.runtime.redactor.data(entry["history"]) if entry else [],
            "development_cases": [case.id for case in self.contract.cases if case.pool == "development"],
            "protected_cases": [case.id for case in self.contract.cases if case.pool == "regression"],
            "editable_steps": sorted(self.contract.editable_steps),
            "edit_limit": self.editing_budget()["limit"],
        }

    def audit(self, round_id: str) -> Json:
        """Run the held-back audit and disclose aggregate results to the host."""
        row = self._row(round_id)
        request = EvolutionRound.model_validate_json(row["request"])
        if not row["promoted"] or not request.candidate:
            raise ATRError("audit_unavailable", "the candidate has not been promoted")
        if self._configuration(request.baseline) != request.configuration:
            raise ATRError("unfair_pair", "the audit configuration differs from the evaluated round")
        trials = [self._trial(request.candidate, case, f"evolve:{round_id}:audit:{case.id}")
                  for case in self.contract.cases if case.pool == "audit"]
        return {"passed": sum(t.success is True for t in trials), "total": len(trials)}

    def _transition_payload(self, envelope: Json) -> Json:
        self._check_contract()
        payload = validate(7, "request", envelope)["payload"]
        action = "create" if payload["action"] == "promote" else "rollback"
        self.runtime.control.authorize_tool(self.context, self.tool, action)
        if (payload["root_budget_ref"] != self.context.root_task_id
                or payload["policy_ref"] != self.revision
                or payload["expected_active"]["tool_id"] != self.tool
                or payload["target"]["tool_id"] != self.tool
                or payload["target"] == payload["expected_active"]):
            raise ATRError("transition_binding", "transition must bind this task, policy and distinct versions")
        return payload

    def authorize_transition(self, envelope: Json) -> str:
        payload = self._transition_payload(envelope)
        key = (self.context.root_task_id, payload["authorization_ref"])
        with self.runtime.store.transaction() as db:
            self._transition_payload(envelope)
            db.execute("INSERT OR IGNORE INTO release_transitions(task,authorization,request) "
                       "VALUES (?,?,?)", (*key, canonical(envelope)))
            row = db.execute("SELECT request FROM release_transitions WHERE task=? AND authorization=?", key).fetchone()
            if row["request"] != canonical(envelope):
                raise ATRError("transition_binding", "authorization already binds another transition")
        return str(payload["authorization_ref"])

    def _rollback_trials(
        self, version: str, case_ids: list[str],
    ) -> tuple[dict[str, Trial], list[str]]:
        """Replay every incident and protected case, including pinned downstream workflows."""
        self._require_oracle()
        runtime = self.runtime
        runtime.control.authorize_tool(self.context, self.tool, "rollback")
        program, row = runtime.registry.program(self.tool, version)
        if not row["reviewed"] or row["state"] not in ACTIVE:
            raise ATRError("review_required", "rollback target must be reviewed and selectable")
        runtime._trusted_closure(program)
        config = self._configuration(program)
        _, active = self._current_baseline()
        failed = [f"{item['id']}@{item['version']}" for item in self.impact()["uncovered"]]
        protected = [c.id for c in self.cases.values() if c.pool == "regression"]
        trials = {}
        for key in dict.fromkeys([*case_ids, *protected]):
            case = self.cases.get(key)
            if not case:
                failed.append(key)
                continue
            subject, shadow = program, None
            if case.downstream:
                subject, _ = runtime.registry.program(case.downstream.tool_id, case.downstream.version)
                if active and active != version:
                    shadow = (Dependency(tool_id=self.tool, version=active), program)
            trial = self._trial(
                subject, case, f"rollback-check:{self.revision[:16]}:{active}:{version}:{key}",
                shadow=shadow, require_pure_effects=True,
            )
            trials[key] = trial
            if (trial.success is not True or trial.unauthorized_effect
                    or (case.downstream and not self._ran_descendant(trial.run_id, version))):
                failed.append(key)
        if self._configuration(program) != config or self._current_baseline()[1] != active:
            raise ATRError("rollback_evidence", "configuration or active version changed during replay")
        return trials, failed

    def validate_rollback(
        self, version: str, case_id: str, *, prior_repairs: list[str] | None = None,
    ) -> str:
        self._check_contract()
        runtime = self.runtime
        runtime.control.authorize_tool(self.context, self.tool, "rollback")
        case = self.cases.get(case_id)
        if case is None or case.pool != "regression" or case.downstream or case.expected_error:
            raise ATRError("rollback_evidence", "rollback needs a positive representative regression case")
        program, row = runtime.registry.program(self.tool, version)
        if not row["reviewed"] or row["state"] not in ACTIVE:
            raise ATRError("review_required", "rollback target must be reviewed and selectable")
        runtime._trusted_closure(program)
        config = self._configuration(program)
        if prior_repairs is not None:
            trials, failed = self._rollback_trials(version, [case_id, *prior_repairs])
            if failed:
                raise ATRError("rollback_regression", "rollback failed: " + ", ".join(failed))
            trial = trials[case_id]
        else:
            trial = self._trial(program, case, f"rollback:{self.revision[:16]}:{version}:{case.id}",
                                require_pure_effects=True)
            if trial.success is not True or trial.unauthorized_effect:
                raise ATRError("rollback_evidence", "representative rollback replay did not pass")
        ref = f"rollback/{trial.run_id}"
        with runtime.store.transaction() as db:
            if self._configuration(program) != config:
                raise ATRError("rollback_evidence", "configuration changed during rollback replay")
            db.execute("INSERT OR IGNORE INTO rollback_validations VALUES (?,?,?,?,?,?)",
                       (self.context.root_task_id, ref, self.tool, version, self.revision, config))
        return ref

    def _promote_independent(self, db: sqlite3.Connection, payload: Json) -> None:
        runtime = self.runtime
        event = db.execute(
            """SELECT data FROM events WHERE task=? AND kind='evolution_independent_evaluation'
               AND json_extract(data,'$.data.result.payload.report_ref')=?""",
            (self.context.root_task_id, payload["validation_ref"]),
        ).fetchone()
        if not event:
            raise ATRError("promotion_evidence", "independent evaluation is absent")
        checked = json.loads(event["data"])["data"]
        result = validate(5, "result", checked["result"])["payload"]
        round_id = result["candidate_ref"]
        row = self._row(round_id)
        request = EvolutionRound.model_validate_json(row["request"])
        program = request.candidate
        if (not program or result["decision"] != "eligible" or result["pool_audit_ref"] != self.revision
                or request.parent != payload["expected_active"]["version"]
                or program.manifest.version != payload["target"]["version"]
                or self._configuration(request.baseline) != request.configuration):
            raise ATRError("promotion_evidence", "evaluation does not qualify the bound candidate")
        if request.admission and request.admission.get("require_audit_exposure"):
            gate = AuditGateResult.model_validate(checked["audit_gate"])
            if gate.decision != "eligible" or gate.audit_target_repairs < 1:
                raise ATRError("promotion_evidence", "the repair lacks an independent audit")
        impact = self.impact()
        if impact["uncovered"]:
            raise ATRError("missing_release_evidence", "active dependents lack protected cases")
        represented = {item["case"] for item in checked["run_refs"]}
        required = {(item["id"], item["version"]) for item in impact["consumers"]}
        proven = {(case.downstream.tool_id, case.downstream.version)
                  for case in self.cases.values() if case.downstream and case.id in represented}
        if required - proven:
            raise ATRError("missing_release_evidence", "downstream replays must cover active dependents")
        host_cases = []
        by_id = {item["case"]: item["candidate"] for item in checked["run_refs"]}
        for case in self.cases.values():
            if case.downstream or case.expected_error or case.pool not in {"anchor", "regression"}:
                continue
            run = db.execute("SELECT result FROM runs WHERE id=? AND task=? AND review_run=1",
                             (by_id.get(case.id), self.context.root_task_id)).fetchone()
            if not run:
                raise ATRError("promotion_evidence", "a protected replay result is missing")
            outcome = ExecutionResult.model_validate_json(run["result"])
            if outcome.status != "succeeded" or not accepts(case.case.rule, runtime.output(outcome), {}):
                raise ATRError("promotion_evidence", "a protected replay is no longer verifiable")
            host_cases.append(case.case)
        runtime._replay_dependencies(program)
        runtime.control._approve_bound_program(db, program, host_cases)
        runtime._trusted_closure(program)
        review = ReviewReport(tool_id=self.tool, version=program.manifest.version, checked_at=runtime.clock(),
                              passed=True, environment=runtime.environment,
                              evidence=[{"round": round_id, "contract": self.revision,
                                         "validation_ref": payload["validation_ref"]}])
        runtime.registry.promote_evaluated(db, program, self.context.root_task_id, request.parent,
                                           review.model_dump(mode="json"))
        db.execute("UPDATE evolution_rounds SET promoted=1 WHERE task=? AND id=? AND project=? AND tool=?",
                   self._round_key(round_id))
        db.execute("UPDATE evolution_issues SET state='resolved' WHERE project=? AND tool=? AND id=?",
                   (*self.owner, request.issue))

    def apply_transition(self, envelope: Json) -> Json:
        runtime = self.runtime
        self._require_oracle()
        with runtime.activity(), runtime.store.transaction() as db:
            payload = self._transition_payload(envelope)
            key = (self.context.root_task_id, payload["authorization_ref"])
            saved = db.execute("SELECT * FROM release_transitions WHERE task=? AND authorization=?", key).fetchone()
            if not saved or saved["request"] != canonical(envelope):
                raise ATRError("transition_binding", "host authorization is absent or differs")
            if saved["result"]:
                return validate(7, "result", json.loads(saved["result"]))
            current, row = runtime.registry.program(self.tool)
            previous = current.manifest.version
            expected, target = payload["expected_active"]["version"], payload["target"]["version"]
            applied, reason = False, "stale_version"
            if previous == expected:
                runtime.control._consume_call(db, self.context)
                if payload["action"] == "promote":
                    if not runtime.store.enabled("auto_create") or not runtime.store.enabled("dynamic_execute"):
                        raise ATRError("creation_disabled", "tool creation or execution is paused")
                    self._promote_independent(db, payload)
                else:
                    program, _ = runtime.registry.program(self.tool, target)
                    proof = db.execute("SELECT * FROM rollback_validations WHERE task=? AND ref=?",
                                       (self.context.root_task_id, payload["validation_ref"])).fetchone()
                    if (not proof or (proof["tool"], proof["version"], proof["policy"],
                                      proof["configuration"]) != (
                            self.tool, target, self.revision, self._configuration(program))):
                        raise ATRError("rollback_evidence", "rollback needs a bound representative replay")
                    runtime._trusted_closure(program)
                    runtime.registry.rollback_bound(db, self.tool, target, expected_active=previous)
                applied, reason = True, "applied"
            receipt = record(7, "result", {
                "status": "applied" if applied else "rejected", "action": payload["action"],
                "current": {"tool_id": self.tool, "version": target if applied else previous},
                "previous": {"tool_id": self.tool, "version": previous},
                "audit_ref": f"release/{payload['authorization_ref']}", "changed_active": applied,
            })
            db.execute("UPDATE release_transitions SET result=?,reason=? WHERE task=? AND authorization=?",
                       (canonical(receipt), reason, *key))
        return receipt

    def transition_receipt(self, audit_ref: str) -> Json:
        self._check_contract()
        row = self.runtime.store.one(
            "SELECT result FROM release_transitions WHERE task=? AND authorization=?",
            (self.context.root_task_id, audit_ref.removeprefix("release/")),
        )
        if not row or not row["result"]:
            raise ATRError("not_found", "transition receipt is unavailable")
        return validate(7, "result", json.loads(row["result"]))["payload"]

    def promote(self, round_id: str) -> str:
        runtime = self.runtime
        self._require_oracle()
        with runtime.activity(), runtime.store.transaction() as db:
            row = self._row(round_id)
            request = EvolutionRound.model_validate_json(row["request"])
            if request.admission or "independent" in json.loads(row["report"] or "{}"):
                raise ATRError("transition_binding", "confirmed candidates need a bound host transition")
            runtime.control.authorize_tool(self.context, self.tool, "create")
            if not runtime.store.enabled("auto_create") or not runtime.store.enabled("dynamic_execute"):
                raise ATRError("creation_disabled", "tool creation or execution is paused")
            report = json.loads(row["report"] or "{}")
            program = request.candidate
            if not program or report.get("decision") != "accepted":
                raise ATRError("promotion_rejected", "the round has no passing candidate")
            if self._configuration(request.baseline) != request.configuration:
                raise ATRError("stale_evaluation", "runtime configuration changed after replay")
            runtime._replay_dependencies(program)
            version = program.manifest.version
            if row["promoted"]:
                return version
            current = runtime.store.one("SELECT version FROM active WHERE id=?", (self.tool,))
            if (current["version"] if current else None) != request.parent:
                raise ATRError("stale_version", "active version changed after evaluation")
            required = {(item["id"], item["version"]) for item in self.impact()["consumers"]}
            verified = {(item["id"], item["version"]) for item in report.get("shadows", [])
                        if item["passed"]}
            failed = any(not item["passed"] for item in report.get("shadows", []))
            if required - verified or failed:
                raise ATRError("missing_release_evidence", "downstream shadow replay must cover active dependents")
            samples = report["samples"]
            host_cases = [case.case for case in self.contract.cases if case.expected_error is None
                          and (case.pool == "anchor" or
                               samples.get(case.id, {}).get("candidate", {}).get("success") is True)]
            runtime.control._approve_bound_program(db, program, host_cases)
            runtime._trusted_closure(program)
            review = ReviewReport(tool_id=self.tool, version=version, checked_at=runtime.clock(),
                                  passed=True, environment=runtime.environment,
                                  evidence=[{"round": round_id, "contract": self.contract.version,
                                             "anchor": report["anchor"]}])
            runtime.registry.promote_evaluated(db, program, self.context.root_task_id,
                                               request.parent, review.model_dump(mode="json"))
            db.execute("UPDATE evolution_rounds SET promoted=1 WHERE task=? AND id=? AND project=? "
                       "AND tool=?", self._round_key(round_id))
            db.execute("UPDATE evolution_issues SET state='resolved' WHERE project=? AND tool=? AND id=?",
                       (*self.owner, request.issue))
        runtime.store.emit("evolution_promoted", runtime.clock(), task=self.context.root_task_id,
                           tool_id=self.tool, version=version, round=round_id, parent=request.parent)
        return version


def first_divergent_step(reference: Trial, observed: Trial) -> str | None:
    if (not reference.trace or len(reference.trace) != len(observed.trace)
            or any(not row["output_ref"] for row in (*reference.trace, *observed.trace))):
        return None
    for expected, actual in zip(reference.trace, observed.trace, strict=True):
        if expected["step"] != actual["step"]:
            return None
        if expected["output_ref"] != actual["output_ref"]:
            return str(actual["step"])
    return None
