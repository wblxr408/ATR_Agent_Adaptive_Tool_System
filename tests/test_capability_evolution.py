from __future__ import annotations

from pathlib import Path

import pytest

from atr.control.authority import ResourceScope
from atr.errors import ATRError
from atr.evolution import Evolution, Proposal
from atr.evolution_followup import basic_proposal, consumer_case, fixture
from atr.evolution_pilot import ISSUE, TOOL, csv_inputs, pilot_contract
from atr.models import Json, Step


def payload4(evo: Evolution, proof: str, cases: list[str] | None = None) -> Json:
    return {
        "plan_version": "1.0.0", "capability_id": "ATR-04", "kind": "request",
        "payload": {
            "issue_id": ISSUE, "trigger": "user_correction", "reproduction_ref": proof,
            "parent": {"tool_id": TOOL, "version": "v1"},
            "development_refs": cases or ["quoted"], "editable_targets": ["steps/parse"],
            "root_budget_ref": evo.context.root_task_id, "max_edits": 1, "max_branches": 1,
        },
    }


def payload5(evo: Evolution, candidate: str) -> Json:
    return {
        "plan_version": "1.0.0", "capability_id": "ATR-05", "kind": "request",
        "payload": {
            "baseline": {"tool_id": TOOL, "version": "v1"}, "candidate_ref": candidate,
            "pools": {
                name: [case.id for case in evo.contract.cases if case.pool == pool]
                for name, pool in (("development", "development"), ("regression", "regression"),
                                   ("selection", "anchor"), ("final_holdout", "audit"))
            },
            "evaluator_ref": evo.revision, "policy_ref": evo.revision,
            "root_budget_ref": evo.context.root_task_id,
        },
    }


def test_confirmed_candidate_is_tied_to_reproduction_and_repeated_correction(
    tmp_path: Path,
) -> None:
    with fixture(tmp_path, pilot_contract(), consumer=True) as evo:
        proof = evo.reproduce_issue(ISSUE, "quoted")
        assert evo.reproduce_issue(ISSUE, "quoted") == proof
        result = evo.propose_confirmed("repair", payload4(evo, proof), basic_proposal("v2"))
        assert result["payload"]["status"] == "proposed"
        assert result["payload"]["changes"] == ["steps/parse"]
        assert result["payload"]["publishable"] is False
        assert evo.runtime.registry.program(TOOL)[0].manifest.version == "v1"
        assert [item["id"] for item in evo.issues()] == [ISSUE]
        assert evo.propose_confirmed("repair", payload4(evo, proof), basic_proposal("v2")) == result


def test_confirmed_proposal_rejects_unreproduced_and_protected_edits(tmp_path: Path) -> None:
    with fixture(tmp_path, pilot_contract()) as evo:
        with pytest.raises(ATRError, match="reproduced"):
            evo.propose_confirmed("fabricated", payload4(evo, "run_nonexistent"), basic_proposal("v2"))
        proof = evo.reproduce_issue(ISSUE, "quoted")
        with pytest.raises(ATRError, match="editable"):
            evo.propose_confirmed("oracle", payload4(evo, proof), Proposal(
                version="v2", step_inputs={"extract": {"operation": "keys", "value": {}}},
            ))
        assert all(hit["id"] != TOOL for hit in evo.runtime.registry.search(TOOL))


def test_candidate_cannot_request_blind_data_or_reset_root_budget(tmp_path: Path) -> None:
    with fixture(tmp_path, pilot_contract()) as fixture_evo:
        ctx = fixture_evo.runtime.control.issue_task(
            scope=ResourceScope(tool_actions={TOOL: ["create", "review"]}), max_calls=3,
        )
        evo = Evolution(fixture_evo.runtime, ctx, fixture_evo.contract)
        proof = evo.reproduce_issue(ISSUE, "quoted")
        with pytest.raises(ATRError, match="development"):
            evo.propose_confirmed("holdout", payload4(evo, proof, ["unseen"]), basic_proposal("v2"))
        with pytest.raises(ATRError) as exc:
            evo.propose_confirmed("over-budget", payload4(evo, proof), basic_proposal("v2"))
        assert exc.value.code == "task_calls"
        context = evo.proposal_context(ISSUE)
        assert "unseen" not in str(context) and "丙" not in str(context)


def test_independent_replay_can_accept_equal_quality_and_fewer_calls(tmp_path: Path) -> None:
    contract = pilot_contract()
    contract.initial.manifest.steps[0].inputs = csv_inputs("full")
    contract.initial.manifest.steps.append(Step(
        name="duplicate", tool_id="native.json", version="v1",
        inputs={"operation": "format", "value": {"$step": "parse.value"}},
    ))
    contract.editable_steps.add("duplicate")
    contract.removable_steps = ["duplicate"]
    with fixture(tmp_path, contract, consumer=True) as evo:
        evo.begin("prune", "extra-call", Proposal(version="v2", remove_steps=["duplicate"]))
        result = evo.evaluate_independent(payload5(evo, "prune"))["payload"]
        assert result["decision"] == "eligible"
        assert result["net_quality_delta"] == 0 and result["aux_metric_met"] is True
        assert result["retained_success"] + result["retained_failure"] == 6
        assert evo.runtime.registry.program(TOOL)[0].manifest.version == "v1"


def test_deployment_without_matched_bills_cannot_promote_call_reduction(tmp_path: Path) -> None:
    contract = pilot_contract()
    contract.initial.manifest.steps[0].inputs = csv_inputs("full")
    contract.initial.manifest.steps.append(Step(
        name="duplicate", tool_id="native.json", version="v1",
        inputs={"operation": "format", "value": {"$step": "parse.value"}},
    ))
    contract.editable_steps.add("duplicate")
    contract.removable_steps = ["duplicate"]
    contract=type(contract).model_validate(contract.model_dump(exclude={"objective"}))
    with fixture(tmp_path, contract, consumer=True) as evo:
        evo.begin("prune", "extra-call", Proposal(version="v2", remove_steps=["duplicate"]))
        result = evo.evaluate_independent(payload5(evo, "prune"))["payload"]
        assert result["decision"] == "hold"
        assert result["net_quality_delta"] == 0 and result["aux_metric_met"] is False
        assert result["retained_success"] + result["retained_failure"] == 6
        assert evo.runtime.registry.program(TOOL)[0].manifest.version == "v1"


def test_independent_replay_rejects_cheaper_candidate_with_protected_loss(tmp_path: Path) -> None:
    with fixture(tmp_path, pilot_contract()) as evo:
        evo.begin("bad", "drops-empty", Proposal(
            version="v2", step_inputs={"parse": csv_inputs("nonempty")},
        ))
        result = evo.evaluate_independent(payload5(evo, "bad"))["payload"]
        assert result["decision"] == "rejected"
        assert result["protected_regressions"] >= 1


def test_independent_replay_holds_on_overlapping_or_unscored_cases(tmp_path: Path) -> None:
    contract = pilot_contract()
    contract.cases[-1].case.inputs = contract.cases[0].case.inputs.copy()
    with fixture(tmp_path, contract) as evo:
        evo.begin("repair", ISSUE, basic_proposal("v2"))
        before = evo.runtime.store.rows("SELECT id FROM runs")
        result = evo.evaluate_independent(payload5(evo, "repair"))["payload"]
        assert result["decision"] == "hold"
        assert result["independent_holdout"] is False
        assert evo.runtime.store.rows("SELECT id FROM runs") == before
        assert "unseen" not in str(evo.proposal_context(ISSUE))
    with fixture(tmp_path / "missing", pilot_contract()) as fixture_evo:
        ctx = fixture_evo.runtime.control.issue_task(
            scope=ResourceScope(tool_actions={TOOL: ["create", "review"]}), max_calls=4,
        )
        evo = Evolution(fixture_evo.runtime, ctx, fixture_evo.contract)
        evo.begin("repair", ISSUE, basic_proposal("v2"))
        result = evo.evaluate_independent(payload5(evo, "repair"))["payload"]
        assert result["decision"] == "hold" and result["unscored"] > 0


def test_independent_replay_requires_protected_downstream_case(tmp_path: Path) -> None:
    contract = pilot_contract()
    plain = next(case for case in contract.cases if case.id == "plain")
    _, protected = consumer_case(plain)
    contract.cases.append(protected)
    with fixture(tmp_path, contract, consumer=True) as evo:
        evo.begin("repair", ISSUE, basic_proposal("v2"))
        request = payload5(evo, "repair")
        full = evo.evaluate_independent(request)["payload"]
        assert full["decision"] == "eligible" and full["retained_success"] >= 6
        request["payload"]["pools"]["regression"].remove(protected.id)
        assert evo.evaluate_independent(request)["payload"]["decision"] == "hold"
