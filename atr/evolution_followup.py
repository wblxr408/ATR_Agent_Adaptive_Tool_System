"""Run the second CSV evolution batch with the real host replay entry point."""

from __future__ import annotations

import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from typing import Literal

from atr.control.authority import BehaviorRule, ResourceScope, TrustedCase
from atr.errors import ATRError
from atr.evals import ReplayPair, decide_replay
from atr.evolution import Evolution, EvolutionContract, Proposal, ReplayCase
from atr.evolution_csv_cases import development_cases
from atr.evolution_pilot import (
    ISSUE,
    TOOL,
    LocalRouter,
    csv_inputs,
    open_runtime,
    pilot_contract,
    register,
)
from atr.evolution_policy import AdaptiveEdits, review_requirements
from atr.models import Check, Dependency, Json, Manifest, Program, Step, canonical
from atr.native_tools import builtins

CONSUMER = "pilot.csv-consumer"


@contextmanager
def fixture(root: Path, contract: EvolutionContract, *, consumer: bool = False) -> Iterator[Evolution]:
    workspace = root / "workspace"
    workspace.mkdir(parents=True)
    with open_runtime(root / "control", workspace, LocalRouter()) as runtime:
        scope = ResourceScope(tool_actions={
            tool: ["create", "review", "rollback"]
            for tool in (TOOL, CONSUMER, "native.csv", "native.json")
        })
        context = runtime.control.issue_task(scope=scope, budget_usd=0, max_calls=240)
        for program, cases, _ in builtins():
            if program.manifest.id in scope.tool_actions:
                register(runtime, context, program, cases)
        if consumer:
            baseline = next(case for case in contract.cases if case.id == "plain")
            register(runtime, context, contract.initial, [baseline.case])
            downstream, downstream_case = consumer_case(baseline)
            register(runtime, context, downstream, [downstream_case.case])
        evolution = Evolution(runtime, context, contract)
        evolution.configure()
        yield evolution


def consumer_case(source: ReplayCase) -> tuple[Program, ReplayCase]:
    program = Program(manifest=Manifest(id=CONSUMER, description="CSV consumer", scope="global",
        kind="workflow", output_schema={"type": "object"},
        dependencies=[Dependency(tool_id=TOOL, version="v1")],
        steps=[Step(name="rows", tool_id=TOOL, version="v1", inputs={"$input": ""})]))
    rule = BehaviorRule(checks=[Check(expected_path="rows.extract.value",
                                     expected=source.case.rule.checks[0].expected)])
    return program, ReplayCase(id="consumer", case=TrustedCase(rule=rule, inputs=source.case.inputs),
        downstream=Dependency(tool_id=CONSUMER, version="v1"), pool="regression",
        source="consumer uses the full JSON row shape")


def outcome_code(action: Callable[[], object]) -> str | None:
    try:
        action()
    except ATRError as exc:
        return exc.code
    return None


def prepared_contract(*, adaptive: bool = False) -> EvolutionContract:
    contract = pilot_contract()
    contract.edit_limit = 2
    if adaptive:
        contract.adaptive = AdaptiveEdits()
    for case in contract.cases:
        case.case.inputs["legacy_rows"] = (
            [] if case.id == "empty" else case.case.rule.checks[0].expected)
        case.case.inputs["legacy"] = case.case.inputs["preview"]
    return contract


def wide_proposal(version: str) -> Proposal:
    return Proposal(version=version, step_inputs={"parse": csv_inputs("full"),
        "extract": {"operation": "select", "value": {"$input": "legacy_rows"}, "path": []}})


def basic_proposal(version: str) -> Proposal:
    return Proposal(version=version, step_inputs={"parse": csv_inputs("full")})


def diagnosis_and_development(root: Path) -> tuple[Json, Json]:
    contract = prepared_contract()
    generated, coverage = development_cases({canonical(case.case.inputs) for case in contract.cases})
    generated[0].case.inputs["legacy"] = "name,note\n"
    for case in generated[1:]:
        case.case.inputs["legacy"] = case.case.inputs["full"]
    contract.cases = [*contract.cases, *generated]
    with fixture(root, contract) as evo:
        evo.begin("probe", ISSUE, Proposal(version="v3", step_inputs={"parse": csv_inputs("legacy")}))
        rejected = evo.evaluate("probe")
        expected_rows = evo.cases["quoted"].case.rule.checks[0].expected
        diagnosis = evo.record_diagnosis("probe", "quoted", known_steps={"extract"},
            checks={"parse": BehaviorRule(checks=[Check(expected_path="value", expected=expected_rows)])})
        responsible = diagnosis["newly_attributed"][0]
        evo.begin("repair", ISSUE, Proposal(version="v2", step_inputs={responsible: csv_inputs("full")}))
        repaired = evo.evaluate("repair")
        diagnostic = evo.link_repair("probe", "repair")
        failed = [case.id for case in generated if rejected["classification"].get(case.id) == "regressed"]
        development = {**coverage, "detected_failure": failed[0] if failed else None,
                       "anchor_total": repaired["anchor"]["total"],
                       "confirmation": repaired["confirmations"],
                       "original_cases_regressed": [
                           key for key, value in rejected["classification"].items()
                           if value == "regressed" and not key.startswith("generated-")]}
    return diagnostic, development


def simplification(root: Path) -> Json:
    contract = prepared_contract()
    contract.initial.manifest.steps[0].inputs = csv_inputs("full")
    contract.initial.manifest.steps.append(Step(name="format_duplicate", tool_id="native.json",
        version="v1", inputs={"operation": "format", "value": {"$step": "parse.value"}}))
    contract.editable_steps = contract.editable_steps | {"format_duplicate"}
    contract.removable_steps = ["format_duplicate"]
    contract.input_constraints = {"type": "object", "required": ["full", "preview", "nonempty"],
        "properties": {key: {"type": "string"} for key in ("full", "preview", "nonempty")}}
    with fixture(root, contract) as evo:
        evo.begin("prune", ISSUE, Proposal(version="v2", remove_steps=["format_duplicate"],
                                         apply_constraints=True))
        report = evo.evaluate("prune")
        calls_saved = sum(pair["baseline"]["calls"] - pair["candidate"]["calls"]
                          for pair in report["samples"].values())
        broad = contract.initial.manifest
        promoted = evo.promote("prune")
        scoped = evo.runtime.registry.program(TOOL)[0].manifest
        examples = [("positive", contract.cases[0].case.inputs),
                    ("boundary", contract.cases[2].case.inputs),
                    ("nearby", {"text": "CSV column documentation"})]
        comparison = {label: {name: evo.runtime.registry.compatible(manifest, inputs)
                             for name, manifest in [("supplemented", broad), ("specialized", scoped)]}
                      for label, inputs in examples}
        protect = sum(value == "regressed" for value in report["classification"].values())
        chosen = ("pruned-specialized" if promoted == "v2" and calls_saved > 0 and protect == 0
                  and comparison["positive"]["specialized"] and comparison["boundary"]["specialized"]
                  and not comparison["nearby"]["specialized"] else None)
        return {"calls_saved": calls_saved, "protected_failures": protect, "chosen": chosen,
                "applicability": comparison, "removed_steps": ["format_duplicate"],
                "observations": {
                    "execution_steps": {"before": len(broad.steps), "after": len(scoped.steps)},
                    "preserved_constraints": [case for case, result in report["classification"].items()
                                              if result == "unchanged"],
                    "projection_retained": any(step.name == "extract" for step in scoped.steps),
                    "fixture_coverage": [name for name, _ in examples],
                },
                "decision": report["decision"], "native_search_nearby": bool(evo.runtime.registry.search(
                    TOOL, inputs=examples[-1][1])), "scope_bytes": {
                    "supplemented": len(canonical(broad.input_schema).encode()),
                    "specialized": len(canonical(scoped.input_schema).encode())}}


def archive(root: Path) -> Json:
    with fixture(root, prepared_contract()) as evo:
        evo.begin("old", ISSUE, wide_proposal("v2"))
        evo.archive_branch("old", "combined repair and alternate projection", ttl_seconds=1)
        original = evo.runtime.clock
        later = original() + timedelta(seconds=2)
        evo.runtime.clock = lambda: later
        try:
            expired = evo.branches()[0]["state"]
            expired_error = outcome_code(lambda: evo.evaluate("old"))
            evo.begin("duplicate", ISSUE, wide_proposal("v3"))
            duplicate = outcome_code(lambda: evo.archive_branch("duplicate", "repeat the same edit"))
            sample = evo.sample("duplicate", "quoted", "baseline")
            reopened = evo.archive_branch("duplicate", "repeat after observing the missing row",
                                          evidence_run=sample.run_id)
            report = evo.evaluate("duplicate")
        finally:
            evo.runtime.clock = original
        return {"expired": expired, "expired_replay": expired_error, "duplicate_blocked": duplicate,
                "reopened_with_evidence": reopened, "replayed_decision": report["decision"],
                "alternatives": evo.branches()}


def release(root: Path) -> Json:
    contract = prepared_contract(adaptive=True)
    with fixture(root, contract, consumer=True) as evo:
        limited = evo.editing_budget()
        evo.begin("uncovered", ISSUE, basic_proposal("v2"))
        evo.evaluate("uncovered")
        blocked = outcome_code(lambda: evo.promote("uncovered"))
        _, scenario = consumer_case(next(case for case in contract.cases if case.id == "plain"))
        contract.version = "covered-v2"
        contract.cases = [*contract.cases, scenario]
        covered = Evolution(evo.runtime, evo.context, contract)
        covered.configure()
        covered.begin("covered", ISSUE, basic_proposal("v2"))
        result = covered.evaluate("covered")
        version = covered.promote("covered")
        return {"uncovered_promotion": blocked, "covered_promotion": version,
                "uncovered_limit": limited["limit"], "shadows": result["shadows"],
                "review_kinds": {"workflow": review_requirements("workflow", shared=True),
                                 "runtime": review_requirements("runtime"),
                                 "oracle": review_requirements("oracle")}}


Mode = Literal["fixed", "ledger", "adaptive", "combined"]


def ablation_run(root: Path, mode: Mode) -> Json:
    contract = prepared_contract(adaptive=mode in {"adaptive", "combined"})
    contract.max_rounds = 2
    rounds = []
    with fixture(root, contract) as evo:
        for index, version in enumerate(("v2", "v3"), 1):
            start = time.perf_counter()
            proposal = wide_proposal(version)
            rejected_before = mode in {"ledger", "combined"} and any(
                attempt["decision"] == "rejected" for attempt in evo.proposal_context(ISSUE)["attempts"])
            if rejected_before or evo.editing_budget()["limit"] < 2:
                proposal = basic_proposal(version)
            round_id = f"ablation-{index}"
            evo.begin(round_id, ISSUE, proposal)
            report = evo.evaluate(round_id)
            if report["decision"] == "accepted":
                evo.promote(round_id)
            classes = report["classification"]
            unchanged_success = sum(
                sample["baseline"]["success"] is True and sample["candidate"]["success"] is True
                for sample in report["samples"].values())
            successful_base = sum(sample["baseline"]["success"] is True
                                  for sample in report["samples"].values())
            rounds.append({"decision": report["decision"], "reason": report["reason"],
                           "net_gain": report["usage"]["net_repairs"],
                           "retained": unchanged_success, "baseline_successes": successful_base,
                           "regressions": sum(value == "regressed" for value in classes.values()),
                           "per_case": classes, "editing": report["editing"],
                           "runtime_calls": report["usage"]["replay"]["calls"] + report["usage"]["anchor"]["calls"],
                           "duration_ms": round((time.perf_counter() - start) * 1000)})
        total_calls = sum(item["runtime_calls"] for item in rounds)
        gain = sum(item["net_gain"] for item in rounds if item["decision"] == "accepted")
        return {"case_ids": [case.id for case in contract.cases], "round_limit": contract.max_rounds,
                "call_limit": 240, "usd_budget": 0, "api_requests": 0, "rounds": rounds,
                "first_budget": rounds[0]["editing"]["limit"], "next_budget": rounds[1]["editing"]["limit"],
                "dollars_per_net_repair": None,
                "total_calls": total_calls, "accepted_gain": gain,
                "accepted_gain_per_100_runtime_calls": round(100 * gain / total_calls, 3)}


def run_followup(home: Path | None) -> Json:
    if home:
        home.mkdir(parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix="atr-evolution-followup-", dir=home))
    diagnostic, development = diagnosis_and_development(root / "development")
    release_report = release(root / "release")
    modes: tuple[Mode, ...] = ("fixed", "ledger", "adaptive", "combined")
    ablation = {mode: [ablation_run(root / f"{mode}-{repeat}", mode) for repeat in range(2)]
                for mode in modes}
    editor = AdaptiveEdits()
    stable = decide_replay([ReplayPair(case=f"reg-{i}", baseline=True, candidate=False)
                            for i in range(2)])[0]
    return {"root": str(root), "diagnosis": diagnostic, "development": development,
            "simplification": simplification(root / "simplification"), "archive": archive(root / "archive"),
            "release": release_report, "ablation": ablation,
            "editing": {"before": ablation["adaptive"][0]["first_budget"],
                        "disagreement": ablation["adaptive"][0]["next_budget"],
                        "no_evidence": editor.budget(2, [[None]], 0)["limit"],
                        "uncovered_shared": release_report["uncovered_limit"],
                        "stable_regression": stable}}
