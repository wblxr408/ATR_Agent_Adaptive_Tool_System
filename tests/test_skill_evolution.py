"""The host's local CSV evolution pilot, through the installed CLI entry point."""

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from atr.cli import main
from atr.control.authority import ResourceScope
from atr.errors import ATRError
from atr.evolution import Evolution, Proposal
from atr.evolution_pilot import (
    ISSUE,
    TOOL,
    LocalRouter,
    csv_inputs,
    open_runtime,
    pilot_contract,
    register,
)
from atr.native_tools import builtins


@pytest.fixture
def evolution(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    with open_runtime(tmp_path / "control", workspace, LocalRouter()) as runtime:
        context = runtime.control.issue_task(scope=ResourceScope(tool_actions={
            tool: ["create", "review"] for tool in (TOOL, "native.csv", "native.json")}),
            max_calls=1000)
        for program, cases, _ in builtins():
            if program.manifest.id in {"native.csv", "native.json"}:
                register(runtime, context, program, cases)
        evo = Evolution(runtime, context, pilot_contract())
        evo.configure()
        yield evo


def test_competing_first_publications_and_stale_rules(evolution):
    evo = evolution
    for round_id, version in [("a", "v2"), ("b", "v3")]:
        evo.begin(round_id, ISSUE, Proposal(version=version, step_inputs={"parse": csv_inputs("full")}))
        assert evo.evaluate(round_id)["decision"] == "accepted"

    def publish(round_id):
        try:
            return evo.promote(round_id)
        except ATRError as exc:
            return exc.code
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(publish, ["a", "b"]))
    assert results.count("stale_version") == 1
    assert evo.runtime.registry.program(TOOL)[0].manifest.version in results
    updated = Evolution(evo.runtime, evo.context, evo.contract.model_copy(update={"min_gain": 2}))
    updated.configure()
    with pytest.raises(ATRError, match="contract"):
        evo.promote("a")


def test_proposal_context_and_step_snapshot_are_usable(evolution):
    evo = evolution
    evo.begin("bad", ISSUE, Proposal(version="v2", step_inputs={"parse": csv_inputs("nonempty")}))
    assert evo.evaluate("bad")["decision"] == "rejected"
    context = evo.proposal_context(ISSUE)
    assert context["attempts"][-1]["patch"]["parse"] == csv_inputs("nonempty")
    assert context["attempts"][-1]["classification"]["empty"] == "regressed"
    assert "empty" in context["protected_cases"]
    assert "reordered" not in context["development_cases"]
    snapshot = evo.step_input("bad", "quoted", "candidate", "extract")
    assert snapshot["value"] == [{"name": "甲", "note": "A"}, {"name": "中,文", "note": "B"}]
    evo.observe_issue(ISSUE, impact=3, cause="instruction", evidence_run_id=context["attempts"][-1]["run_id"])
    evo.observe_issue("one-off", impact=5, cause="environment", reproducible=False)
    assert evo.issues()[0]["id"] == ISSUE
    assert evo.proposal_context(ISSUE)["cause"] == "instruction"
    with pytest.raises(ATRError):
        evo.step_input("bad", "reordered", "candidate", "extract")
    evo.begin("drift", ISSUE, Proposal(version="v3", step_inputs={"parse": csv_inputs("full")}))
    evo.runtime.policy.max_limits.timeout_seconds -= 1
    drift = evo.evaluate("drift")
    assert drift["decision"] == "deferred"
    assert set(drift["classification"].values()) == {"invalid"}
    assert all(delta is None for delta in drift["deltas"].values())


def test_unhealthy_oracle_empty_patch_and_stopping_limit(evolution):
    evo = evolution
    bounded = Evolution(evo.runtime, evo.context, evo.contract.model_copy(update={"max_stalled_rounds": 1}))
    bounded.configure()
    with pytest.raises(ATRError) as bad:
        bounded.begin("bad", ISSUE, Proposal(version="v2", step_inputs={"other": {}}))
    assert bad.value.code == "patch_scope"
    bounded.begin("empty", ISSUE, None)
    assert bounded.evaluate("empty")["reason"] == "empty_proposal"
    assert bounded.issues() == []
    with pytest.raises(ATRError) as stopped:
        bounded.begin("again", ISSUE, None)
    assert stopped.value.code == "evolution_budget"
    broken = bounded.contract.model_copy(deep=True)
    broken.controls[-1].changes = {}
    evaluator = Evolution(evo.runtime, evo.context, broken)
    evaluator.configure()
    assert evaluator.oracle()["false_passes"] == ["extra-file"]
    with pytest.raises(ATRError) as unhealthy:
        evaluator.begin("empty", ISSUE, None)
    assert unhealthy.value.code == "unhealthy_oracle"


def test_oracle_release_preserves_independent_controls(evolution):
    original = evolution
    changed = original.contract.model_copy(deep=True, update={"version": "oracle-v2"})
    quoted = next(case for case in changed.cases if case.id == "quoted")
    quoted.case.rule.checks[0].expected = quoted.case.rule.checks[0].expected[:1]
    rejected = Evolution(original.runtime, original.context, changed)
    with pytest.raises(ATRError) as fail:
        original.release_oracle(rejected, reviewer="independent-host")
    assert fail.value.code == "oracle_release_rejected"
    assert original.oracle()["false_passes"] == []
    replacement = Evolution(original.runtime, original.context,
                            original.contract.model_copy(update={"version": "oracle-v3"}))
    receipt = original.release_oracle(replacement, reviewer="independent-host")
    assert receipt["version"] == "oracle-v3"
    assert receipt["old_controls_checked"] == len(original.contract.controls)
    assert replacement.oracle()["false_passes"] == []
    with pytest.raises(ATRError) as stale:
        original.release_oracle(replacement, reviewer="independent-host")
    assert stale.value.code == "stale_evaluation"


def test_csv_evolution_runs_and_reports_actual_host_acceptance(tmp_path, capsys):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    command = [
        "--workspace", str(workspace), "--home", str(tmp_path / "control"), "evolve-csv",
    ]
    try:
        status = main(command)
    except SystemExit as exc:
        status = exc.code
    streams = capsys.readouterr()
    assert status == 0, streams.err or streams.out
    report = json.loads(streams.out)

    assert report["oracle"]["false_passes"] == []
    assert report["oracle"]["false_rejects"] == []
    assert set(report["oracle"]["rejected"]) == {"missing-row", "wrong-field", "extra-file"}
    assert report["decisions"] == {
        "auxiliary_only": "accepted", "protected_regression": "rejected",
        "missing_evidence": "deferred", "unauthorized_effect": "rejected",
    }
    assert report["localization"] == {
        "parse_loss": "parse", "projection_loss": "extract", "incomplete": None,
    }
    assert report["repair"]["classification"]["quoted"] == "fixed"
    assert report["regression"]["classification"]["empty"] == "regressed"
    assert report["repair"]["decision"] == "accepted"
    assert report["repair"]["anchor"] == {"passed": 1, "total": 1}
    assert report["audit"] == {"passed": 1, "total": 1}
    assert report["regression"]["decision"] == "rejected"
    assert report["versions"] == {
        "unregistered_candidate_visible": False,
        "before_promotion": "v1",
        "after_promotion": "v2",
        "after_rollback": "v1",
        "conflict": "stale_version",
    }
    assert report["outputs"]["before"] == "甲"
    assert report["outputs"]["after"] == "中,文"
    assert report["outputs"]["rolled_back"] == "甲"
    assert report["budget"]["blocked"] == "cost_budget"
    assert report["budget"]["provider_requests"] == 1
    assert report["budget"]["settled_usd"] == 0.2
    assert report["budget"]["net_savings_usd"] is None
    assert report["rounds"]["resumed_run_id"] == report["rounds"]["first_run_id"]
    assert report["rounds"]["attempts"] >= 2
    assert report["rounds"]["reopened"] is True
    assert report["rounds"]["same_round_once"] is True
    assert Path(report["control_home"]).is_relative_to(tmp_path / "control")
