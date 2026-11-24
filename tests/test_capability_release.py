from __future__ import annotations

import json
import tomllib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from atr.capability_contract import record
from atr.client_install import preview_staged_configs, stage_release
from atr.errors import ATRError
from atr.evolution import Evolution
from atr.evolution_followup import basic_proposal, consumer_case, fixture
from atr.evolution_pilot import ISSUE, TOOL, pilot_contract
from atr.models import Cost, ExecuteRequest, Json
from atr.native import NativeSession


def frozen_contract():
    contract = pilot_contract()
    plain = next(case for case in contract.cases if case.id == "plain")
    contract.cases.append(consumer_case(plain)[1])
    return contract


def qualify(evo: Evolution, name: str, version: str) -> str:
    evo.begin(name, ISSUE, basic_proposal(version))
    result = evo.evaluate_independent(record(5, "request", {
        "baseline": {"tool_id": TOOL, "version": "v1"}, "candidate_ref": name,
        "pools": {
            name: [case.id for case in evo.contract.cases if case.pool == pool]
            for name, pool in (("development", "development"), ("regression", "regression"),
                               ("selection", "anchor"), ("final_holdout", "audit"))
        },
        "evaluator_ref": evo.revision, "policy_ref": evo.revision,
        "root_budget_ref": evo.context.root_task_id,
    }))["payload"]
    assert result["decision"] == "eligible"
    return result["report_ref"]


def transition(evo: Evolution, action: str, expected: str, target: str, proof: str) -> Json:
    return record(7, "request", {
        "action": action, "expected_active": {"tool_id": TOOL, "version": expected},
        "target": {"tool_id": TOOL, "version": target}, "authorization_ref": f"host/{action}/{target}",
        "validation_ref": proof, "policy_ref": evo.revision,
        "root_budget_ref": evo.context.root_task_id,
    })


def test_two_host_promotions_have_one_atomic_winner(tmp_path: Path, contract_evidence) -> None:
    with fixture(tmp_path, frozen_contract(), consumer=True) as evo:
        a = transition(evo, "promote", "v1", "v2", qualify(evo, "first", "v2"))
        b = transition(evo, "promote", "v1", "v3", qualify(evo, "second", "v3"))
        evo.authorize_transition(a)
        evo.authorize_transition(b)
        with ThreadPoolExecutor(2) as pool:
            results = [item["payload"] for item in pool.map(evo.apply_transition, (a, b))]
        winner = next(item for item in results if item["changed_active"])
        denied = next(item for item in results if not item["changed_active"])
        assert denied["status"] == "rejected" and denied["current"] == winner["current"]
        assert evo.runtime.registry.program(TOOL)[0].manifest.version == winner["current"]["version"]
        assert evo.apply_transition(a)["payload"] == results[0]
        contract_evidence(7, (a, b)[results.index(winner)], winner, {"other_promotion": denied})


def test_existing_binding_never_switches_to_new_active_version(tmp_path: Path, contract_evidence) -> None:
    with fixture(tmp_path, frozen_contract(), consumer=True) as evo:
        case = evo.cases["plain"].case
        old = evo.runtime.control.authorize_operation(evo.context, ExecuteRequest(
            root_task_id=evo.context.root_task_id, mode="tool", tool_id=TOOL, inputs=case.inputs,
        ), business_key="old-version-binding", rule=case.rule)
        request = transition(evo, "promote", "v1", "v2", qualify(evo, "repair", "v2"))
        evo.authorize_transition(request)
        release_result = evo.apply_transition(request)["payload"]
        assert release_result["current"]["version"] == "v2"
        observed = evo.runtime.execute(old, context=evo.context)
        assert observed.status == "succeeded" and observed.version == "v1"
        contract_evidence(7, request, release_result, {"approved_version": old.version,
                          "executed_version": observed.version, "execution": observed.run_id})


def test_rollback_replays_reviewed_version_and_preserves_history(tmp_path: Path, contract_evidence) -> None:
    with fixture(tmp_path, frozen_contract(), consumer=True) as evo:
        request = transition(evo, "promote", "v1", "v2", qualify(evo, "repair", "v2"))
        evo.authorize_transition(request)
        before = evo.apply_transition(request)["payload"]
        proof = evo.validate_rollback("v1", "plain")
        rollback = transition(evo, "rollback", "v2", "v1", proof)
        evo.authorize_transition(rollback)
        after = evo.apply_transition(rollback)["payload"]
        assert after["status"] == "applied" and after["previous"]["version"] == "v2"
        assert after["current"]["version"] == "v1"
        case = evo.cases["plain"].case
        rebound = evo.runtime.control.authorize_operation(evo.context, ExecuteRequest(
            root_task_id=evo.context.root_task_id, mode="tool", tool_id=TOOL, inputs=case.inputs,
        ), business_key="selected-after-rollback", rule=case.rule)
        execution = evo.runtime.execute(rebound, context=evo.context)
        assert execution.status == "succeeded" and execution.version == "v1"
        assert evo.transition_receipt(before["audit_ref"])["current"]["version"] == "v2"
        assert evo.runtime.registry.program(TOOL, "v2")[0].manifest.version == "v2"
        contract_evidence(7, rollback, after, {"business_replay": execution.run_id,
                          "prior_promotion": evo.transition_receipt(before["audit_ref"])})


def export_request(version: str, approval: str, key: str) -> Json:
    return record(9, "request", {
        "release": {"tool_id": TOOL, "version": version}, "approval_ref": approval,
        "staging_ref": key, "clients": ["codex", "claude"],
        "capability_matrix_ref": "native/pure-atr-run/v1",
    })


def export(evo: Evolution, version: str, approval: str, key: str) -> Json:
    return stage_release(evo, export_request(version, approval, key))


def release(evo: Evolution, action: str, expected: str, target: str) -> Json:
    proof = qualify(evo, "stage-repair", target) if action == "promote" else evo.validate_rollback(target, "plain")
    request = transition(evo, action, expected, target, proof)
    evo.authorize_transition(request)
    return evo.apply_transition(request)["payload"]


def test_staged_clients_share_reviewed_pinned_artifact(tmp_path: Path, contract_evidence) -> None:
    with fixture(tmp_path, frozen_contract(), consumer=True) as evo:
        approval = release(evo, "promote", "v1", "v2")["audit_ref"]
        result = export(evo, "v2", approval, "fixture/atr-09-a01")["payload"]
        assert result["status"] == "staged" and result["installed"] is False
        bundle = evo.runtime.home / "staged-releases" / result["audit_ref"].split("/")[-1]
        manifests = {}
        for client in ("codex", "claude"):
            folder = bundle / client
            data = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
            manifests[client] = data
            assert data["release"] == {"tool_id": TOOL, "version": "v2"}
            assert data["approval_ref"] == approval and data["entrypoints"] == ["atr_run"]
            assert 'version="v2"' in (folder / "SKILL.md").read_text(encoding="utf-8")
            assert {item.name for item in folder.iterdir()} == {"manifest.json", "SKILL.md", "mcp.json"}
        with NativeSession(evo.runtime.home, package=result["audit_ref"]) as session:
            inputs = evo.cases["plain"].case.inputs
            execution = session.run(TOOL, inputs, "ready", version="v2")
            assert execution["status"] == "succeeded"
            assert session.run(TOOL, inputs, "wrong-version", version="v1")["error"] == "native_version_not_approved"
        contract_evidence(9, export_request("v2", approval, "fixture/atr-09-a01"), result,
                          {"manifests": manifests, "native_run": execution["run_id"]})


def test_staging_refuses_unapproved_candidate_and_caller_material(tmp_path: Path, contract_evidence) -> None:
    with fixture(tmp_path, frozen_contract(), consumer=True) as evo:
        proof = qualify(evo, "private-not-published", "v2")
        request = transition(evo, "promote", "v1", "v2", proof)
        evo.authorize_transition(request)
        denied = export(evo, "v2", "release/host/promote/v2", "PRIVATE_TOKEN_MARKER")["payload"]
        assert denied["status"] == "rejected" and not any(denied["packages"].values())
        staged = list((evo.runtime.home / "staged-releases").glob("*"))
        assert not staged
        contract_evidence(9, export_request("v2", "release/host/promote/v2", "PRIVATE_TOKEN_MARKER"),
                          denied, {"exported_bundles": len(staged)})


def test_staged_upgrade_and_rollback_preview_preserve_client_settings(tmp_path: Path, contract_evidence) -> None:
    with fixture(tmp_path, frozen_contract(), consumer=True) as evo:
        v2 = release(evo, "promote", "v1", "v2")
        upgrade = export(evo, "v2", v2["audit_ref"], "fixture/upgrade")["payload"]["audit_ref"]
        v1 = release(evo, "rollback", "v2", "v1")
        reverted = export(evo, "v1", v1["audit_ref"], "fixture/rollback")["payload"]
        rollback = reverted["audit_ref"]
        initial_codex = 'model = "user-model"\n[mcp_servers.other]\ncommand = "other"\n'
        initial_claude = {"theme": "dark", "mcpServers": {"other": {"command": "other"}}}
        new_codex, new_claude = preview_staged_configs(evo.runtime, upgrade, initial_codex, initial_claude)
        old_codex, old_claude = preview_staged_configs(evo.runtime, rollback, new_codex, new_claude)
        codex = tomllib.loads(old_codex)
        assert codex["model"] == "user-model" and codex["mcp_servers"]["other"]["command"] == "other"
        assert old_claude["theme"] == "dark" and old_claude["mcpServers"]["other"]["command"] == "other"
        for server in (codex["mcp_servers"]["atr"], old_claude["mcpServers"]["atr"]):
            assert server["args"][server["args"].index("--package") + 1] == rollback
        assert upgrade not in old_codex and upgrade not in json.dumps(old_claude)
        assert initial_claude["mcpServers"] == {"other": {"command": "other"}}
        contract_evidence(9, export_request("v1", v1["audit_ref"], "fixture/rollback"), reverted,
                          {"upgraded": upgrade, "rolled_back": rollback,
                           "codex_model": codex["model"], "claude_theme": old_claude["theme"],
                           "other_server_preserved": True})


def enroll(evo: Evolution) -> tuple[str, str]:
    from atr.evolution_migration import freeze_rollout_cost

    approval = release(evo, "promote", "v1", "v2")["audit_ref"]
    package = export(evo, "v2", approval, "fixture/gate")["payload"]["audit_ref"]
    proof = evo.validate_rollback("v1", "plain")
    freeze_rollout_cost(evo, "policy/local-budget", 50)
    return package, proof


def gate_request(package: str, family: str, stamp: str) -> Json:
    return record(10, "request", {
        "task_family": family, "release": {"tool_id": TOOL, "version": "v2"},
        "package_ref": package, "cost_policy_ref": "policy/local-budget",
        "pair_matrix_ref": f"pairs/{stamp}", "host_review_ref": f"host/review/{stamp}",
    })


def observed_pair(evo: Evolution, client: str, stamp: str, proof: str, *,
                  estimated: bool = False, permission_pass: bool = True, package: str | None = None):
    from atr.evolution_migration import RolloutPair

    case = evo.cases["plain"].case
    runs = {}
    bills = {}
    candidate_task = None
    for version, amount in (("v1", 0.0002), ("v2", 0.0001)):
        key = f"{client}/{stamp}/{version}"
        task = evo.context.root_task_id
        if package and version == "v2":
            with NativeSession(evo.runtime.home, package=package, client=client) as session:
                result = session.run(TOOL, case.inputs, key, version=version)
                runs[version] = result["run_id"]
                task = candidate_task = session.context.root_task_id
        else:
            bound = evo.runtime.control.authorize_operation(evo.context, ExecuteRequest(
                root_task_id=task, mode="tool", tool_id=TOOL,
                version=version, inputs=case.inputs,
            ), business_key=key, rule=case.rule)
            runs[version] = evo.runtime.execute(bound, context=evo.context).run_id
        bills[version] = f"billing/{key}"
        evo.runtime.ledger.record(task, Cost(
            category="main_llm", currency="USD", amount=amount, estimated=estimated,
            provider="local-billing-fixture", billing_ref=bills[version],
        ), runs[version], entry_id=bills[version])
    return RolloutPair(client_version=f"fixture-{client}-1", before_run=runs["v1"], after_run=runs["v2"],
                       candidate_task=candidate_task,
                       before_receipt=bills["v1"], after_receipt=bills["v2"],
                       permission_pass=permission_pass, misfires=0, rollback_ref=proof)


def test_incomplete_client_pair_only_holds_its_task_family(tmp_path: Path, contract_evidence) -> None:
    from atr.evolution_migration import decide_rollout, rollout_status

    with fixture(tmp_path, frozen_contract(), consumer=True) as evo:
        package, proof = enroll(evo)
        clients = {name: observed_pair(evo, name, "workflow", proof) for name in ("codex", "claude")}
        approved = decide_rollout(evo, gate_request(package, "workflow", "workflow"), clients)
        assert approved["payload"]["status"] == "eligible"
        only_codex = {"codex": observed_pair(evo, "codex", "single", proof)}
        hold = decide_rollout(evo, gate_request(package, "single", "single"), only_codex)["payload"]
        assert hold["status"] == "hold" and hold["clients"]["claude"] is None
        assert "claude/missing_pair" in hold["reason_refs"]
        assert rollout_status(evo, "workflow") == approved
        contract_evidence(10, gate_request(package, "single", "single"), hold,
                          {"unaffected_family": rollout_status(evo, "workflow")})


def test_rollout_requires_host_verified_actual_costs_and_rollback_evidence(tmp_path: Path, contract_evidence) -> None:
    from atr.evolution_migration import decide_rollout

    with fixture(tmp_path, frozen_contract(), consumer=True) as evo:
        package, proof = enroll(evo)
        pairs = {name: observed_pair(evo, name, "estimate", proof, estimated=True)
                 for name in ("codex", "claude")}
        held = decide_rollout(evo, gate_request(package, "workflow", "estimate"), pairs)["payload"]
        assert held["status"] == "hold" and held["clients"]["codex"]["confirmed_saving_microusd"] is None
        pairs = {name: observed_pair(evo, name, "actual", proof, package=package) for name in ("codex", "claude")}
        swapped = decide_rollout(evo, gate_request(package, "workflow", "wrong-client"), {
            "codex": pairs["claude"], "claude": pairs["codex"],
        })["payload"]
        assert swapped["status"] == "hold" and not any(swapped["clients"].values())
        accepted = decide_rollout(evo, gate_request(package, "workflow", "actual"), pairs)["payload"]
        assert accepted["status"] == "eligible"
        assert accepted["clients"]["codex"]["confirmed_saving_microusd"] == 100
        assert accepted["host_decision_ref"] == "host/review/actual"
        contract_evidence(10, gate_request(package, "workflow", "actual"), accepted,
                          {"estimated_only": held, "swapped_clients": swapped,
                           "amount_source": "local-billing-fixture"})


def test_protected_rollout_regression_applies_authorized_rollback(tmp_path: Path, monkeypatch,
                                                                 contract_evidence) -> None:
    from atr.evolution_migration import decide_rollout

    with fixture(tmp_path, frozen_contract(), consumer=True) as evo:
        package, proof = enroll(evo)
        clients = {name: observed_pair(evo, name, "approved", proof) for name in ("codex", "claude")}
        assert decide_rollout(evo, gate_request(package, "workflow", "approved"), clients)["payload"][
            "status"] == "eligible"
        rollback = transition(evo, "rollback", "v2", "v1", proof)
        evo.authorize_transition(rollback)
        real = evo.runtime._workflow

        def workflow(program, *args, **kwargs):
            if (program.manifest.id, program.manifest.version) == (TOOL, "v2"):
                raise ATRError("behavior_contract", "observed protected regression")
            return real(program, *args, **kwargs)

        monkeypatch.setattr(evo.runtime, "_workflow", workflow)
        clients = {name: observed_pair(evo, name, "regression", proof) for name in ("codex", "claude")}
        request = gate_request(package, "workflow", "regression")
        cut = decide_rollout(evo, request, clients, rollback=rollback)
        assert cut["payload"]["status"] == "rollback_required"
        assert "release/host/rollback/v1" in cut["payload"]["reason_refs"]
        assert evo.runtime.registry.program(TOOL)[0].manifest.version == "v1"
        assert decide_rollout(evo, request, clients, rollback=rollback) == cut
        contract_evidence(10, request, cut, {"rollback": evo.transition_receipt("release/host/rollback/v1")})
