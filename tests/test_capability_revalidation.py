from pathlib import Path

from pytest import MonkeyPatch

from atr.capability_contract import record
from atr.errors import ATRError
from atr.evolution import Evolution
from atr.evolution_followup import CONSUMER, fixture
from atr.evolution_pilot import TOOL, pilot_contract
from atr.models import ExecuteRequest, Json


def change(evo: Evolution, key: str, signal: str, ref: str) -> Json:
    return record(8, "request", {
        "change_id": key, "signal": signal, "changed_ref": ref,
        "index_ref": "registry/pinned-dependencies/v1",
        "rules_ref": "host/selective-review/v1", "root_budget_ref": evo.context.root_task_id,
    })


def test_unrelated_change_does_not_replay_or_move_retention(tmp_path: Path, contract_evidence) -> None:
    with fixture(tmp_path, pilot_contract(), consumer=True) as evo:
        rt = evo.runtime
        before = rt.registry.stats(CONSUMER, "v1")
        runs = rt.store.rows("SELECT id FROM runs")
        request = change(evo, "unrelated", "dependency_change", "unrelated.tool@v1")
        result = rt.revalidate_change(request, context=evo.context)["payload"]
        assert result["action"] == "no_action" and not result["affected_versions"]
        assert rt.store.rows("SELECT id FROM runs") == runs
        assert rt.registry.stats(CONSUMER, "v1") == before
        contract_evidence(8, request, result, {"new_replays": len(rt.store.rows("SELECT id FROM runs")) - len(runs)})


def test_dependency_change_replays_only_pinned_consumer(tmp_path: Path, contract_evidence) -> None:
    with fixture(tmp_path, pilot_contract(), consumer=True) as evo:
        rt = evo.runtime
        request = change(evo, "dependency", "dependency_change", f"{TOOL}@v1")
        result = rt.revalidate_change(request, context=evo.context)
        payload = result["payload"]
        assert payload["action"] == "replay"
        assert payload["affected_versions"] == [{"tool_id": CONSUMER, "version": "v1"}]
        [run_id] = payload["case_refs"]
        run = rt.store.one("SELECT tool_id,version,review_run,eligible FROM runs WHERE id=?", (run_id,))
        assert run == {"tool_id": CONSUMER, "version": "v1", "review_run": 1, "eligible": 0}
        assert rt.revalidate_change(request, context=evo.context) == result
        contract_evidence(8, request, result, {"run": run})


def test_timeout_preserves_release_and_recurring_contract_error_holds(tmp_path: Path, contract_evidence,
                                                                      monkeypatch: MonkeyPatch) -> None:
    with fixture(tmp_path, pilot_contract(), consumer=True) as evo:
        rt = evo.runtime
        case = evo.cases["plain"].case
        real = rt._workflow
        failing = "timed_out"

        def workflow(program, *args, **kwargs):
            if program.manifest.id == TOOL:
                raise ATRError(failing, "injected runtime outcome")
            return real(program, *args, **kwargs)

        def run(key: str) -> None:
            approved = rt.control.authorize_operation(evo.context, ExecuteRequest(
                root_task_id=evo.context.root_task_id, mode="tool", tool_id=TOOL,
                version="v1", inputs=case.inputs,
            ), business_key=key, rule=case.rule)
            assert rt.execute(approved, context=evo.context).error_code == failing

        monkeypatch.setattr(rt, "_workflow", workflow)
        run("timeout")
        initial = rt.registry.program(TOOL, "v1")[1]["state"]
        timeout = change(evo, "timeout", "transient_failure", f"{TOOL}@v1")
        timeout_result = rt.revalidate_change(timeout, context=evo.context)["payload"]
        assert timeout_result["action"] == "no_action"
        assert rt.registry.program(TOOL, "v1")[1]["state"] == initial
        failing = "behavior_contract"
        run("repeat-1")
        run("repeat-2")
        problem = change(evo, "repeat", "recurrent_failure", f"{TOOL}@v1")
        plan = rt.revalidate_change(problem, context=evo.context)["payload"]
        assert plan["action"] == "hold" and plan["case_refs"]
        assert {entry["tool_id"] for entry in plan["affected_versions"]} == {TOOL, CONSUMER}
        assert rt.registry.program(TOOL, "v1")[1]["state"] == initial
        contract_evidence(8, problem, plan, {"timeout": timeout_result, "release_state": initial})
