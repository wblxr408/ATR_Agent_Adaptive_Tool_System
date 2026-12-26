"""Offline, host-invoked workflow search. Publication remains an explicit ATR-07 operation."""

from __future__ import annotations

import json
from collections.abc import Iterator
from statistics import median
from typing import Any, Literal

from atr.capability_contract import record
from atr.errors import ATRError
from atr.evolution import Evolution, EvolutionRound, Proposal, Trial
from atr.models import Json, Program, canonical
from atr.rsi.archive import RSIArchive, is_admissible, pareto_front
from atr.rsi.attribution import attribute_failure, extract_data_dependencies, references
from atr.rsi.contracts import AuditGateResult, CandidateRecord, DiagnosticSignature, FitnessVector
from atr.rsi.integrity import check_pool_leakage
from atr.storage import digest


def _rebind(value: Any, old: str, new: str) -> Any:
    if isinstance(value, dict):
        if value == {"$input": old}:
            return {"$input": new}
        return {k: _rebind(v, old, new) for k, v in value.items()}
    if isinstance(value, list):
        return [_rebind(item, old, new) for item in value]
    return value


def _variants(program: Program, inputs: Json, editable: set[str]) -> Iterator[tuple[str, Json]]:
    """Try same-type input substitutions. Prefer strict extensions of truncated values."""
    for step in program.manifest.steps:
        if step.name not in editable:
            continue
        for kind, path in dict.fromkeys(references(step.inputs)):
            if kind != "$input" or not path:
                continue
            prefix, _, key = path.rpartition(".")
            siblings = inputs
            for part in prefix.split(".") if prefix else []:
                siblings = siblings.get(part, {}) if isinstance(siblings, dict) else {}
            if not isinstance(siblings, dict):
                continue
            old = siblings.get(key)

            def priority(name: str, siblings: Json = siblings, old: Any = old) -> tuple[bool, str]:
                value = siblings[name]
                extended = (isinstance(old, str | list) and isinstance(value, type(old))
                            and value[:len(old)] == old)
                return not extended, name

            for name in sorted(siblings, key=priority):
                value = siblings[name]
                if ("." in name or not name or (key in siblings
                        and (type(value) is not type(old) or value == old))):
                    continue
                target = f"{prefix}.{name}" if prefix else name
                yield step.name, _rebind(step.inputs, path, target)


def _bucket(delta: int) -> str:
    return "reduced" if delta < 0 else "increased" if delta > 0 else "stable"


class RSIController:
    def __init__(self, evolution: Evolution, archive: RSIArchive) -> None:
        if archive.store is not evolution.runtime.store:
            raise ATRError("search_store", "search evidence must use the host store")
        self.evolution = evolution
        self.archive = archive

    def _proposals(
        self, program: Program, trial: Trial, case_id: str, limit: int, count: int,
        parent: CandidateRecord | None,
    ) -> tuple[DiagnosticSignature, list[Proposal]]:
        evo = self.evolution
        inputs = evo.cases[case_id].case.inputs
        diagnosis = attribute_failure(program, trial.trace, trial.error)
        variants = _variants(program, inputs, evo.contract.editable_steps)
        deps = extract_data_dependencies(program)
        removable = sorted(set(evo.contract.removable_steps).intersection(deps)
                           - set().union(*deps.values()))
        edits: list[tuple[dict[str, Json], list[str]]] = []
        if diagnosis.cause not in {"authorization", "environment"}:
            for step, binding in variants:
                if diagnosis.step and diagnosis.step != step:
                    continue
                if not diagnosis.step:
                    diagnosis = attribute_failure(
                        program, trial.trace, trial.error,
                        expected_vs_actual={"binding": True, "step": step},
                    )
                changes = {step: binding}
                simple: tuple[dict[str, Json], list[str]] = (changes, [])
                combined = [(changes, [name]) for name in removable if name != step and limit >= 2]
                if parent and parent.operator == "rebind_and_prune":
                    edits.extend([*combined, simple])
                else:
                    edits.extend([simple, *combined])
                if len(edits) >= count:
                    break
            if len(program.manifest.steps) > 1:
                edits.extend(({}, [name]) for name in removable)
        versions = evo.runtime.store.rows("SELECT version FROM tools WHERE id=?", (evo.tool,))
        version = max([int(program.manifest.version[1:]), *(int(r["version"][1:]) for r in versions)])
        proposals = [
            Proposal(version=f"v{version + i}", step_inputs=inputs_by_step, remove_steps=removed)
            for i, (inputs_by_step, removed) in enumerate(edits[:count], 1)
        ]
        return diagnosis, proposals

    def _screen(
        self, round_id: str, case_id: str, diagnosis: DiagnosticSignature,
        parent: CandidateRecord | None, operator: str,
    ) -> CandidateRecord:
        evo = self.evolution
        saved = EvolutionRound.model_validate_json(evo._row(round_id)["request"])
        assert saved.candidate
        if evo._configuration(saved.baseline) != saved.configuration:
            raise ATRError("stale_evaluation", "environment changed during search")
        # Never expose audit observations to selection. ATR-05 reuses the host run identities.
        cases = [c for c in evo.cases.values() if c.pool != "audit"]
        pairs, trace = evo._paired_evidence(saved, round_id, cases)
        size = len(canonical(saved.candidate).encode())
        calls = sum(p.candidate_calls for p in pairs)
        fitness = FitnessVector(
            fixed_cases=sum(p.delta == 1 for p in pairs),
            regressions=sum(p.delta == -1 for p in pairs),
            protected_failures=sum(p.protected and p.candidate is False for p in pairs),
            unknown_cases=sum(p.delta is None for p in pairs),
            unauthorized_effects=sum(p.unauthorized_effect for p in pairs),
            tool_calls=calls, latency_ms=median([r["candidate_ms"] for r in trace]) if trace else 0,
            body_bytes=size,
        )
        repaired = any(p.case == case_id and p.delta == 1 for p in pairs)
        candidate = CandidateRecord(
            id=round_id, project=evo.owner[0], artifact_id=evo.tool,
            parent_id=parent.id if parent else None, generation=parent.generation + 1 if parent else 1,
            base_version=saved.baseline.manifest.version, operator=operator, patch_ref=round_id,
            policy_revision=evo.revision, pool_revision=evo.revision,
            diagnostic_cause=f"{diagnosis.cause}.{diagnosis.subtype}", diagnosis=diagnosis,
            edit_scope="single" if len(evo._changed_steps(saved)) == 1 else "multiple",
            call_delta_bucket=_bucket(calls - sum(p.baseline_calls for p in pairs)),
            size_delta_bucket=_bucket(size - len(canonical(saved.baseline).encode())),
            fitness=fitness, state="active" if repaired and is_admissible(fitness) else "rejected",
        )
        self.archive.insert(candidate)
        return candidate

    def _previous_review(
        self, issue: str, case_id: str, active: str, trigger: str,
    ) -> Json | None:
        """Reuse the host's committed ATR-05 proof, never a score supplied by the archive."""
        evo = self.evolution
        rows = evo.runtime.store.rows(
            """SELECT r.id,r.request,e.data FROM evolution_rounds r JOIN events e
                 ON e.task=r.task AND e.kind='evolution_independent_evaluation'
                AND json_extract(e.data,'$.data.result.payload.report_ref') =
                    json_extract(r.report,'$.independent.report_ref')
               WHERE r.task=? AND r.project=? AND r.tool=? AND r.revision=? AND r.promoted=0
                 AND json_extract(r.request,'$.issue')=? AND json_extract(r.request,'$.parent')=?
                 AND json_extract(r.request,'$.admission.require_audit_exposure')=1""",
            (evo.context.root_task_id, *evo.owner, evo.revision, issue, active),
        )
        for row in rows:
            saved = EvolutionRound.model_validate_json(row["request"])
            assert saved.admission and saved.candidate
            request = saved.admission["request"]
            if request["development_refs"] != [case_id] or request["trigger"] != trigger:
                continue
            if saved.configuration != evo._configuration(saved.baseline):
                raise ATRError("stale_evaluation", "environment changed since the independent review")
            winner = next((r for r in self.archive.records(*evo.owner)
                           if r.id == row["id"] and r.state == "audited"), None)
            if winner is None or winner.diagnosis is None:
                continue
            proof = json.loads(row["data"])["data"]
            return self._handoff(winner, saved, proof["result"],
                                 AuditGateResult.model_validate(proof["audit_gate"]))
        return None

    def _handoff(
        self, winner: CandidateRecord, saved: EvolutionRound, evaluation: Json, gate: AuditGateResult,
    ) -> Json:
        evo = self.evolution
        assert saved.candidate
        summary = evaluation["payload"]
        result: Json = {"decision": summary["decision"], "winner": winner, "audit": gate,
                        "evaluation": evaluation, "diagnosis": winner.diagnosis, "transition": None}
        if summary["decision"] == gate.decision == "eligible" and gate.audit_target_repairs:
            result["transition"] = record(7, "request", {
                "action": "promote", "expected_active": {"tool_id": evo.tool, "version": saved.parent},
                "target": {"tool_id": evo.tool, "version": saved.candidate.manifest.version},
                "authorization_ref": f"host/{winner.id}", "validation_ref": summary["report_ref"],
                "policy_ref": evo.revision, "root_budget_ref": evo.context.root_task_id,
            })
        return result

    def run(
        self, issue: str, case_id: str, *, max_candidates: int = 3,
        source_groups: dict[str, str] | None = None,
        trigger: Literal["user_correction", "recurrent_failure"] = "user_correction",
    ) -> Json:
        """Run a host-confirmed correction and return an *unsigned* transition for host review."""
        evo = self.evolution
        evo._require_oracle()
        program, active = evo._current_baseline()
        result: Json = {"decision": "hold", "transition": None}
        if not active or evo.impact()["uncovered"] or max_candidates < 1:
            return {**result, "reason": "missing_release_prerequisites"}
        if check_pool_leakage(evo.contract.cases, program.manifest.input_schema,
                              source_groups=source_groups):
            return {**result, "reason": "pool_leakage"}
        previous = self._previous_review(issue, case_id, active, trigger)
        if previous:
            return previous
        trial = evo._reproduce_trial(issue, case_id)
        root = evo.context.root_task_id
        baseline = {"tool_id": evo.tool, "version": active}
        limit = evo.editing_budget()["limit"]
        parent = self.archive.select_parent(*evo.owner)
        # A historical elite may suggest an operator. Always regenerate the patch on active.
        diagnosis, proposals = self._proposals(
            program, trial, case_id, limit,
            min(max_candidates, evo.contract.max_rounds, evo.contract.max_stalled_rounds), parent,
        )
        diagnosis.issue_id, diagnosis.reproducible = issue, True
        diagnosis.evidence_runs.insert(0, trial.run_id)
        result["diagnosis"] = diagnosis
        if not proposals:
            return {**result, "reason": "no_permitted_edit"}
        with evo.runtime.store.transaction() as db:
            evo._check_contract()
            db.execute("""UPDATE evolution_issue_evidence SET cause=?
                          WHERE project=? AND tool=? AND id=? AND run_id=?""",
                       (diagnosis.cause, *evo.owner, issue, trial.run_id))
        request = record(4, "request", {
            "issue_id": issue, "trigger": trigger, "reproduction_ref": trial.run_id,
            "parent": baseline, "root_budget_ref": root, "development_refs": [case_id],
            "editable_targets": [f"steps/{k}" for k in sorted(evo.contract.editable_steps)],
            "max_edits": limit, "max_branches": len(proposals),
        })
        candidates = []
        parent_key = parent.id if parent else "root"
        for proposal in proposals:
            key = [root, *evo.owner, evo.revision, issue, active, parent_key, proposal.model_dump(mode="json")]
            round_id = "rsi-" + digest(canonical(key))[:24]
            operator = ("rebind_and_prune" if proposal.step_inputs else "prune") if (
                proposal.remove_steps) else "rebind"
            try:
                evo.propose_confirmed(round_id, request, proposal, hypothesis=round_id,
                                      require_audit_exposure=True)
            except ATRError as exc:
                if exc.code not in {"evolution_budget", "branch_budget", "task_calls", "task_expired"}:
                    raise
                break
            candidates.append(self._screen(round_id, case_id, diagnosis, parent, operator))
        front = pareto_front(candidates)
        if not front:
            return {**result, "reason": "no_admissible_repair"}
        # Deterministic structural costs break ties before noisy timing measurements.
        winner = min(front, key=lambda c: (-c.fitness.fixed_cases, c.fitness.tool_calls,
                                           c.fitness.body_bytes, c.id))
        saved = EvolutionRound.model_validate_json(evo._row(winner.id)["request"])
        assert saved.candidate
        if evo._current_baseline()[1] != active:
            return {**result, "reason": "stale_parent"}
        pools = {key: [c.id for c in evo.cases.values() if c.pool in group] for key, group in (
            ("development", {"development"}), ("regression", {"regression"}),
            ("selection", {"anchor", "confirmation"}), ("final_holdout", {"audit"}),
        )}
        evaluation, gate = evo._evaluate_independent(record(5, "request", {
            "baseline": baseline, "candidate_ref": winner.id, "pools": pools,
            "evaluator_ref": evo.revision, "policy_ref": evo.revision, "root_budget_ref": root,
        }), require_audit_exposure=True)
        decision = evaluation["payload"]["decision"]
        if decision == "rejected" or gate.decision == "rejected":
            self.archive.mark_rejected(*evo.owner, winner.id)
        elif decision == "eligible" and gate.decision == "eligible":
            self.archive.mark_audited(*evo.owner, winner.id)
        self.archive.retire_dominated(*evo.owner)
        return self._handoff(winner, saved, evaluation, gate)
