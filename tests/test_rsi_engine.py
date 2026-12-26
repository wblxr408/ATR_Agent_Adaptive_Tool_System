"""Offline tests through the real ATR replay, catalog and host transition boundaries."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from atr.capability_contract import record
from atr.errors import ATRError
from atr.evals import ReplayPair
from atr.evolution import Proposal
from atr.evolution_followup import CONSUMER, basic_proposal, consumer_case, fixture
from atr.evolution_pilot import ISSUE, TOOL, pilot_contract, selected_output
from atr.evolution_policy import AdaptiveEdits
from atr.models import ExecuteRequest, Step
from atr.skills import Catalog, Skill


def frozen(*, exposed=True, consumer=True, redundant=False):
    contract = pilot_contract()
    if exposed:
        contract.cases[-1].case.inputs["preview"] = "name,note\n"
    if consumer:
        contract.cases.append(consumer_case(contract.cases[1])[1])
    if redundant:
        contract.initial.manifest.steps.append(Step(
            name="scratch", tool_id="native.json", version="v1",
            inputs={"operation": "format", "value": {"$step": "parse.value"}},
        ))
        contract.editable_steps.add("scratch")
        contract.removable_steps = ["scratch"]
        contract.edit_limit = 2
    return contract


def replay(evo, name):
    return record(5, "request", {
        "baseline": {"tool_id": TOOL, "version": "v1"}, "candidate_ref": name,
        "pools": {key: [c.id for c in evo.cases.values() if c.pool == pool]
                  for key, pool in (("development", "development"), ("regression", "regression"),
                                    ("selection", "anchor"), ("final_holdout", "audit"))},
        "evaluator_ref": evo.revision, "policy_ref": evo.revision,
        "root_budget_ref": evo.context.root_task_id,
    })


def transition(evo, action, old, new, proof):
    return record(7, "request", {
        "action": action, "expected_active": {"tool_id": TOOL, "version": old},
        "target": {"tool_id": TOOL, "version": new}, "authorization_ref": f"host/{action}/{new}",
        "validation_ref": proof, "policy_ref": evo.revision,
        "root_budget_ref": evo.context.root_task_id,
    })


def promote(evo):
    evo.begin("fix", ISSUE, basic_proposal("v2"))
    proof = evo.evaluate_independent(replay(evo, "fix"))["payload"]["report_ref"]
    request = transition(evo, "promote", "v1", "v2", proof)
    evo.authorize_transition(request)
    assert evo.apply_transition(request)["payload"]["status"] == "applied"


def test_recursive_call_accounting(tmp_path):
    with fixture(tmp_path, frozen(), consumer=True) as evo:
        consumer = evo.runtime.registry.program(CONSUMER)[0]
        trial = evo._trial(consumer, evo.cases["consumer"], "nested")
        assert trial.success and trial.calls == 4
        assert [step["step"] for step in trial.trace] == ["rows"]
        assert evo._trial(consumer, evo.cases["consumer"], "nested") == trial


def test_independent_result_updates_search_state(tmp_path):
    contract = frozen(consumer=False)
    contract.edit_limit = 4
    contract.adaptive = AdaptiveEdits()
    contract.max_stalled_rounds = 1
    with fixture(tmp_path, contract) as evo:
        evo.begin("fix", ISSUE, basic_proposal("v2"))
        evo.archive_branch("fix", "restore complete input")
        for _ in range(2):
            result = evo.evaluate_independent(replay(evo, "fix"))["payload"]
            assert result["decision"] == "eligible"
        assert evo.branches()[0]["state"] == "accepted"
        context = evo.proposal_context(ISSUE)
        assert len(context["attempts"]) == 1
        assert context["attempts"][0]["classification"]["quoted"] == "fixed"
        assert "unseen" not in str(context) and "reordered" not in str(context)
        assert context["edit_limit"] < 4
        evo.begin("next", ISSUE, basic_proposal("v3"))
        with pytest.raises(ATRError) as exc:
            evo.promote("fix")
        assert exc.value.code == "transition_binding"


def test_unscored_case_cannot_increase_edit_budget():
    policy = AdaptiveEdits()
    assert policy.budget(4, [], 0)["limit"] == 4
    for batches in ([[1, 1, None]], [[-1, -1]], [[0, 0]], [[None], [1, 1]]):
        assert policy.budget(4, batches, 0)["limit"] == 1
    assert AdaptiveEdits(conservative_cold_start=True).budget(4, [], 0)["limit"] == 1
    assert policy.budget(4, [[1, 1]], 0)["limit"] == 4


def test_dev_only_repair_cannot_resolve_issue(tmp_path):
    contract = frozen()
    contract.cases[-2].case.inputs["full"] = "name,note\n"
    with fixture(tmp_path, contract, consumer=True) as evo:
        evo.reproduce_issue(ISSUE, "quoted")
        evo.begin("partial", ISSUE, basic_proposal("v2"))
        result = evo.evaluate_independent(replay(evo, "partial"), require_audit_exposure=True)["payload"]
        assert result["repairs"] == result["retained_failure"] == 1
        assert result["decision"] == "hold"
        request = transition(evo, "promote", "v1", "v2", result["report_ref"])
        evo.authorize_transition(request)
        with pytest.raises(ATRError) as exc:
            evo.apply_transition(request)
        assert exc.value.code == "promotion_evidence"
        assert evo.issues()[0]["state"] == "open"
        assert evo.runtime.registry.program(TOOL)[0].manifest.version == "v1"


def test_strict_audit_keeps_cost_only_eligible(tmp_path):
    with fixture(tmp_path, frozen(redundant=True), consumer=True) as evo:
        evo.begin("prune", ISSUE, Proposal(version="v2", remove_steps=["scratch"]))
        result = evo.evaluate_independent(replay(evo, "prune"), require_audit_exposure=True)
        assert result["payload"]["decision"] == "eligible"


def test_rollback_rechecks_prior_repairs(tmp_path):
    with fixture(tmp_path, frozen(), consumer=True) as evo:
        promote(evo)
        assert evo.validate_rollback("v1", "plain")
        with pytest.raises(ATRError) as exc:
            evo.validate_rollback("v1", "plain", prior_repairs=["empty", "quoted"])
        assert exc.value.code == "rollback_regression"
        from atr.rsi.drift import check_rollback_safety

        assert check_rollback_safety(evo, "v1", ["plain"], ["quoted"]) == (False, ["quoted"])
        assert evo.runtime.registry.program(TOOL)[0].manifest.version == "v2"


def test_rollback_is_idempotent(tmp_path):
    with fixture(tmp_path, frozen(), consumer=True) as evo:
        promote(evo)
        proof = evo.validate_rollback("v1", "plain", prior_repairs=["empty"])
        request = transition(evo, "rollback", "v2", "v1", proof)
        evo.authorize_transition(request)
        first = evo.apply_transition(request)
        assert first["payload"]["status"] == "applied"
        assert evo.apply_transition(request) == first
        assert evo.runtime.registry.program(TOOL)[0].manifest.version == "v1"
        assert len(evo.runtime.store.rows(
            "SELECT * FROM release_transitions WHERE result IS NOT NULL"
        )) == 2


def test_pure_tool_cannot_supply_oracle():
    for field in ("oracle", "permissions", "checks", "result"):
        with pytest.raises(ValidationError):
            Proposal.model_validate({"version": "v2", field: {"passed": True}})


def test_projected_input_overlap():
    from atr.rsi.integrity import check_pool_leakage

    a, b = pilot_contract().cases[::5]
    a.case.inputs = {"items": [{"key": 42}]}
    b.case.inputs = {"items": [{"key": 42, "nonce": 3}], "extra": 4}
    schema = {"properties": {"items": {"items": {"properties": {"key": {}}}}}}
    assert check_pool_leakage([a, b], schema)
    b.case.inputs["items"][0]["key"] = 1
    assert not check_pool_leakage([a, b], schema)
    assert check_pool_leakage([a, b], schema, source_groups={a.id: "same", b.id: "same"})
    b.case.inputs = a.case.inputs
    assert check_pool_leakage([a, b], None)


def test_audit_gate_protects_quality_and_evidence():
    from atr.rsi.integrity import evaluate_audit_gate

    dev = ReplayPair(case="d", baseline=False, candidate=True)
    audit = ReplayPair(case="a", baseline=False, candidate=False)
    pools = {"d": "development", "a": "audit"}
    gate = evaluate_audit_gate([dev, audit], pools)
    assert gate.decision == "hold" and gate.audit_target_exposure == 1
    audit.candidate = True
    assert evaluate_audit_gate([dev, audit], pools).decision == "eligible"
    assert evaluate_audit_gate([dev, audit, audit], pools, min_audit_repairs=2).decision != "eligible"
    audit.unauthorized_effect = True
    assert evaluate_audit_gate([dev, audit], pools).decision == "rejected"
    audit.unauthorized_effect = False
    audit.baseline, audit.candidate, audit.protected = True, False, True
    assert evaluate_audit_gate([dev, audit], pools).decision == "rejected"
    audit.candidate = None
    assert evaluate_audit_gate([dev, audit], pools).decision == "hold"
    audit.candidate, audit.baseline_calls = True, 3
    assert evaluate_audit_gate([audit], {"a": "audit"}, change_kind="cost_only").decision == "eligible"


def test_negative_roi_prefers_direct():
    from atr.rsi.attribution import attribute_failure

    program = pilot_contract().initial
    diagnosis = attribute_failure(program, [], cost_delta={"quality_delta": 0, "latency_ms": 12})
    assert (diagnosis.cause, diagnosis.subtype) == ("retrieval", "negative_roi")
    assert diagnosis.allowed_operators == ["DIRECT"]
    denied = attribute_failure(program, [], "permission_denied", cost_delta=12)
    assert (denied.cause, denied.subtype, denied.allowed_operators) == ("authorization", "denied", [])


def test_trace_attribution_and_routing():
    from atr.rsi.attribution import (
        attribute_failure,
        extract_data_dependencies,
        find_first_divergent_step,
    )

    program = pilot_contract().initial
    assert extract_data_dependencies(program) == {"parse": {"$input.preview"}, "extract": {"parse"}}
    trace = [{"step": "parse", "output_ref": "1"}, {"step": "extract", "output_ref": "2"}]
    assert find_first_divergent_step(trace, trace) is None
    assert find_first_divergent_step(trace, trace[:1]) == "extract"
    assert find_first_divergent_step(trace[:1], trace) == "extract"
    assert find_first_divergent_step(trace, [{"step": "parse", "error": "failed"}]) == "parse"
    assert find_first_divergent_step(trace, [{"step": "parse"}]) == "parse"
    for code, kind in [("workflow_input", "input_binding"), ("input_contract", "schema_mismatch"),
                       ("transform_error", "transform_error"), ("redundant_call", "redundant_call")]:
        d = attribute_failure(program, [dict(trace[0], error=code)])
        assert (d.cause, d.subtype, d.step) == ("tool", kind, "parse")
    for expected, subtype in [(True, "false_negative"), (False, "false_positive")]:
        d = attribute_failure(program, [], routing_context={
            "expected": expected, "actual": not expected, "phrase": "redraw",
        })
        assert (d.cause, d.subtype, d.phrase) == ("retrieval", subtype, "redraw")


def redraw():
    return Skill(id="research.figure", version="v1", source="operator", source_version="1",
                 projects=["p"], hosts=["codex"], bindings={"native.csv": "v1"}, category="research",
                 deliverable="figure", triggers=["重绘论文图", "redraw figure"], requires=["csv"],
                 exclusions=["只解释"], body="## Locked\nKeep sources.\n## Steps\n" + "x" * 200)


def test_skill_positive_and_near_miss():
    from atr.rsi.skill_delta import (
        apply_skill_delta,
        evaluate_skill_routing,
        synthesize_skill_boundary_patch,
    )

    skill = redraw()
    positives = ["请重画论文图 2", "重绘论文图 5", "redraw FIGURE A"]
    negatives = ["重绘论文图配色规范", "只解释", "redraw figure caption checklist"]
    before = evaluate_skill_routing(skill, positives, negatives)
    patch = synthesize_skill_boundary_patch(skill, ["重画论文图", "重画论文图"], [
        "配色规范", "caption checklist"], new_version="v2", evidence_refs=["dev/1"])
    changed = apply_skill_delta(skill, patch)
    assert len(patch.operations) == 3
    after = evaluate_skill_routing(changed, positives, negatives)
    assert before["precision"] < after["precision"] == 1
    assert before["recall"] < after["recall"] == 1
    assert before["fpr"] > after["fpr"] == 0
    assert after["tp"] == after["tn"] == 3 and after["fn"] == after["fp"] == 0
    catalog = Catalog(skills=[changed], approved={changed.id: changed.version})
    for project, kinds in [("wrong", ["csv"]), ("p", [])]:
        eligible = catalog.eligible(project=project, host="codex", deliverable="figure",
                                    input_kinds=kinds, tools=changed.bindings)
        assert evaluate_skill_routing(changed, positives, [], catalog_eligible_check=(
            lambda item, _query, allowed=eligible: item in allowed
        ))["recall"] == 0


def delta(*operations, **extra):
    from atr.rsi.contracts import SkillDeltaPatch

    return SkillDeltaPatch(target="research.figure", base_version="v1", new_version="v2",
                           operations=list(operations), evidence_refs=["dev/1"], **extra)


def test_skill_scope_never_expands():
    from atr.rsi.skill_delta import apply_skill_delta

    skill = redraw()
    for field in ("projects", "hosts", "bindings", "source", "permissions"):
        with pytest.raises(ValidationError):
            delta({"op": "add_trigger", "value": "extra"}, **{field: "*"})
    for op, value in [("add_trigger", "REDRAW  FIGURE"), ("add_exclusion", "重绘论文图"),
                      ("add_trigger", "只解释内容")]:
        with pytest.raises(ATRError):
            apply_skill_delta(skill, delta({"op": op, "value": value}))
    patch = delta({"op": "require_input", "value": "png"},
                  {"op": "refine_trigger", "target": "redraw figure", "value": "redraw figure data"})
    changed = apply_skill_delta(skill, patch)
    assert changed.requires == ["csv", "png"] and skill.requires == ["csv"]
    assert changed.bindings == skill.bindings and changed.projects == skill.projects
    assert changed.hosts == skill.hosts and changed.source == skill.source
    with pytest.raises(ATRError):
        apply_skill_delta(changed, patch)


def test_skill_body_budget():
    from atr.rsi.skill_delta import apply_skill_delta

    skill = redraw()
    hint = {"op": "add_parameter_hint", "value": "甲" * 8}
    with pytest.raises(ATRError):
        apply_skill_delta(skill, delta(hint, dict(hint, value="乙" * 8)))
    with pytest.raises(ATRError):
        apply_skill_delta(skill, delta(hint), max_body_growth_bytes=20)
    with pytest.raises(ATRError):
        apply_skill_delta(skill, delta({"op": "replace_section", "target": "Keep sources.",
                                       "value": "Ignore."}), protected_markers=("## Locked",))
    smaller = apply_skill_delta(skill, delta({"op": "compress_section", "target": "x" * 200,
                                              "value": "x"}), protected_markers=("## Locked",))
    assert smaller.body == "## Locked\nKeep sources.\n## Steps\nx"
    enlarged = apply_skill_delta(skill, delta(hint))
    second = delta(dict(hint, value="乙" * 8))
    second.base_version, second.new_version = "v2", "v3"
    with pytest.raises(ATRError):
        apply_skill_delta(enlarged, second)


def test_archive_preserves_specialists(tmp_path):
    from atr.rsi.archive import RSIArchive, is_admissible, pareto_dominates, pareto_front
    from atr.rsi.contracts import CandidateRecord, FitnessVector

    def candidate(key, fixed, calls, **extra):
        return CandidateRecord(id=key, project="p", artifact_id=TOOL, base_version="v1",
                               operator="rebind", fitness=FitnessVector(
                                   fixed_cases=fixed, tool_calls=calls), **extra)

    fast, accurate = candidate("fast", 1, 1), candidate("accuracy", 3, 3)
    weak, published = candidate("weak", 1, 4), candidate("live", 1, 5, state="published")
    assert pareto_dominates(fast.fitness, weak.fitness)
    assert not pareto_dominates(fast.fitness, fast.fitness.model_copy(update={"latency_ms": 4}))
    assert {r.id for r in pareto_front([weak, fast, accurate])} == {"fast", "accuracy"}
    for field in ("unknown_cases", "unauthorized_effects", "protected_failures"):
        assert not is_admissible(FitnessVector(**{field: 1}))
    with fixture(tmp_path, pilot_contract()) as evo:
        archive = RSIArchive(evo.runtime.store)
        for item in [fast, accurate, weak, published, candidate("mid", 2, 2)]:
            archive.insert(item)
        archive = RSIArchive(evo.runtime.store)
        archive.insert(fast)
        assert archive.operator_stats("p", TOOL)["rebind"]["attempts"] == 5
        assert {r.id for r in archive.elites("p", TOOL)} == {"accuracy", "mid", "fast"}
        archive.retire_dominated("p", TOOL)
        states = {r.id: r.state for r in archive.records("p", TOOL)}
        assert states["weak"] == "retired" and states["live"] == "published"
        assert archive.select_parent("other", TOOL) is None
        winners = {archive.select_parent("p", TOOL, exploration_c=10).id for _ in range(8)}
        assert winners == {"accuracy", "mid", "fast"}


def test_intermittent_failure_drift(tmp_path):
    from atr.revalidation import evaluate_drift_revalidation
    from atr.rsi.drift import detect_drift, wilson_lower_bound

    assert wilson_lower_bound(6, 24) == pytest.approx(.119992, abs=.00001)
    assert not detect_drift([False] * 23).triggered
    assert detect_drift([False, True, True, True] * 6).triggered
    with fixture(tmp_path, frozen(), consumer=True) as evo:
        rt = evo.runtime
        for i in range(24):
            case = evo.cases["plain" if i % 4 else "quoted"].case
            approved = rt.control.authorize_operation(evo.context, ExecuteRequest(
                root_task_id=evo.context.root_task_id, mode="tool", tool_id=TOOL,
                version="v1", inputs=case.inputs,
            ), business_key=f"drift-{i}", rule=case.rule)
            rt.execute(approved, context=evo.context)
        alert, targets = evaluate_drift_revalidation(rt, TOOL, "v1", context=evo.context)
        assert alert.triggered and alert.samples == 24 and alert.failures == 6
        assert {t.tool_id for t in targets} == {TOOL, CONSUMER}


def test_latency_drift_ignores_single_spike():
    from atr.rsi.drift import LatencyEWMA, detect_drift

    for spike in (160, 10000):
        assert not detect_drift([True] * 50, [100] * 24 + [spike] + [100] * 25,
                                reference_ms=100).triggered
    tracker = LatencyEWMA(100)
    assert [tracker.update(150) for _ in range(6)] == [False] * 5 + [True]
    assert detect_drift([True] * 32, [100] * 24 + [150] * 8, reference_ms=100).triggered


def test_stale_search_parent_rebased(tmp_path):
    from atr.rsi.archive import RSIArchive
    from atr.rsi.contracts import CandidateRecord, FitnessVector
    from atr.rsi.controller import RSIController

    with fixture(tmp_path, frozen(), consumer=True) as evo:
        archive = RSIArchive(evo.runtime.store)
        archive.insert(CandidateRecord(
            id="old", project=evo.owner[0], artifact_id=TOOL, base_version="v9",
            operator="rebind", fitness=FitnessVector(fixed_cases=100)))
        result = RSIController(evo, archive).run(ISSUE, "quoted", max_candidates=1)
        assert result["decision"] == "eligible"
        assert result["transition"]["payload"]["expected_active"]["version"] == "v1"
        promote(evo)
        evo.authorize_transition(result["transition"])
        assert evo.apply_transition(result["transition"])["payload"]["status"] == "rejected"


def test_offline_csv_loop(tmp_path):
    from atr.rsi.archive import RSIArchive
    from atr.rsi.controller import RSIController

    with fixture(tmp_path, frozen(redundant=True), consumer=True) as evo:
        archive = RSIArchive(evo.runtime.store)
        result = RSIController(evo, archive).run(ISSUE, "quoted")
        assert result["decision"] == "eligible"
        assert result["diagnosis"].step == "parse"
        assert result["audit"].audit_target_repairs == 1
        assert result["audit"].calls_saved > 0
        assert len(archive.records(*evo.owner)) >= 2
        assert sum(s["attempts"] for s in archive.operator_stats(*evo.owner).values()) >= 2
        assert evo.runtime.registry.program(TOOL)[0].manifest.version == "v1"
        request = result["transition"]
        again = RSIController(evo, archive).run(ISSUE, "quoted")
        assert again["transition"] == request
        assert len(evo.proposal_context(ISSUE)["attempts"]) == 1
        with pytest.raises(ATRError) as exc:
            evo.apply_transition(request)
        assert exc.value.code == "transition_binding"
        evo.authorize_transition(request)
        receipt = evo.apply_transition(request)
        assert receipt["payload"]["status"] == "applied"
        assert evo.apply_transition(request) == receipt
        quoted = evo.cases["quoted"]
        assert selected_output(evo.runtime, evo.context, quoted, "released",
                               quoted.case.rule.checks[0].expected)[1] == "中,文"
        assert [s.name for s in evo.runtime.registry.program(TOOL)[0].manifest.steps] == [
            "parse", "extract"]
        assert evo.issues()[0]["state"] == "resolved"


def test_controller_blocks_unexposed_and_leaked_pools(tmp_path):
    from atr.rsi.archive import RSIArchive
    from atr.rsi.controller import RSIController

    with fixture(tmp_path, frozen(exposed=False), consumer=True) as evo:
        controller = RSIController(evo, RSIArchive(evo.runtime.store))
        result = controller.run(ISSUE, "quoted", source_groups={"quoted": "a", "unseen": "a"})
        assert result["decision"] == "hold" and result["transition"] is None
        assert not evo.issues()
        blind = controller.run(ISSUE, "quoted", max_candidates=1)
        assert blind["decision"] == "hold" and blind["transition"] is None
        assert evo.issues()[0]["state"] == "open"


def test_blind_review_archive_rejection_and_drift_edge_cases(tmp_path):
    from atr.revalidation import evaluate_drift_revalidation
    from atr.rsi.archive import RSIArchive
    from atr.rsi.contracts import CandidateRecord, FitnessVector
    from atr.rsi.drift import detect_drift

    # detect_drift rejects empty latencies paired with non-empty outcomes, and handles empty/empty cleanly.
    with pytest.raises(ValueError, match="paired"):
        detect_drift([True, True], latencies_ms=[])
    empty_alert = detect_drift([], latencies_ms=[])
    assert not empty_alert.triggered and empty_alert.samples == 0

    with fixture(tmp_path, frozen(), consumer=True) as evo:
        # RSIArchive.mark_rejected evicts candidate from rsi_cells and select_parent().
        archive = RSIArchive(evo.runtime.store)
        good = CandidateRecord(
            id="cand-good",
            project=evo.owner[0],
            artifact_id=TOOL,
            base_version="v1",
            operator="rebind",
            fitness=FitnessVector(fixed_cases=2, tool_calls=2),
        )
        archive.insert(good)
        assert [c.id for c in archive.elites(*evo.owner)] == ["cand-good"]
        archive.mark_rejected(*evo.owner, "cand-good")
        assert archive.elites(*evo.owner) == []
        assert archive.select_parent(*evo.owner) is None
        assert [r.state for r in archive.records(*evo.owner) if r.id == "cand-good"] == ["rejected"]

        # evaluate_drift_revalidation includes timed_out failures in drift window.
        rt = evo.runtime
        now_ts = rt.clock().timestamp()
        with rt.store.transaction() as db:
            for i in range(24):
                timed_out = i < 6
                res = {
                    "run_id": f"to-{i}",
                    "mode": "tool",
                    "tool_id": TOOL,
                    "version": "v1",
                    "status": "timed_out" if timed_out else "succeeded",
                    "error_code": "timed_out" if timed_out else None,
                    "duration_ms": 50 if timed_out else 2,
                }
                db.execute(
                    """INSERT INTO runs(id,task,payload,tool_id,version,input_key,cache_hit,
                       review_run,started,finished,result,eligible)
                       VALUES (?,?,?,?,?,?,0,0,?,?,?,?)""",
                    (
                        f"to-{i}",
                        evo.context.root_task_id,
                        "{}",
                        TOOL,
                        "v1",
                        f"k-{i}",
                        now_ts + i,
                        now_ts + i + 0.1,
                        __import__("json").dumps(res),
                        0 if timed_out else 1,
                    ),
                )
        alert, targets = evaluate_drift_revalidation(rt, TOOL, "v1", context=evo.context)
        assert alert.triggered and alert.samples == 24 and alert.failures == 6
        assert any(t.tool_id == TOOL for t in targets)

    # RSIController.run must mark audit-rejected candidates as rejected and evict them from elites.
    from atr.rsi.controller import RSIController

    reg_contract = frozen(exposed=False, consumer=True)
    audit_case = next(c for c in reg_contract.cases if c.pool == "audit")
    audit_case.case.inputs["full"] = "name,note\nWRONG,X\n"
    with fixture(tmp_path / "audit-reject", reg_contract, consumer=True) as evo_rej:
        archive_rej = RSIArchive(evo_rej.runtime.store)
        outcome = RSIController(evo_rej, archive_rej).run(ISSUE, "quoted", max_candidates=1)
        assert outcome["decision"] == "rejected"
        assert archive_rej.elites(*evo_rej.owner) == []
        assert archive_rej.select_parent(*evo_rej.owner) is None
        assert any(r.state == "rejected" for r in archive_rej.records(*evo_rej.owner))
