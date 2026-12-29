"""Reproducible host-operated CSV pilot using the reviewed native tool bundles."""

from __future__ import annotations

import tempfile
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from atr.control.authority import BehaviorRule, ResourceScope, TaskContext, TrustedCase
from atr.errors import ATRError
from atr.evals import ReplayPair, decide_replay
from atr.evolution import (
    CaseSet,
    Evolution,
    EvolutionContract,
    OracleControl,
    Proposal,
    ReplayCase,
    Trial,
    first_divergent_step,
)
from atr.models import (
    Check,
    Cost,
    CreateRequest,
    Dependency,
    ExecuteRequest,
    Intent,
    Json,
    Manifest,
    Program,
    Step,
    utcnow,
)
from atr.native_tools import builtins
from atr.runtime.native import NativeSandbox
from atr.service import Runtime

TOOL = "pilot.csv-rows"
ISSUE = "preview-drops-records"


def csv_inputs(field: str) -> Json:
    return {"operation": "parse", "text": {"$input": field}}


def output_rule(rows: list[dict[str, str]]) -> BehaviorRule:
    return BehaviorRule(checks=[Check(expected_path="extract.value", expected=rows)])


def pilot_contract() -> EvolutionContract:
    steps = [
        Step(name="parse", tool_id="native.csv", version="v1", inputs=csv_inputs("preview")),
        Step(name="extract", tool_id="native.json", version="v1",
             inputs={"operation": "select", "value": {"$step": "parse.value"}, "path": []}),
    ]
    initial = Program(manifest=Manifest(id=TOOL, description="CSV row extraction pilot",
        scope="global", kind="workflow", steps=steps, output_schema={"type": "object"},
        dependencies=[Dependency(tool_id=s.tool_id, version=s.version) for s in steps]))
    first = {"name": "甲", "note": "A"}
    second = {"name": "中,文", "note": "B"}
    empty = {"name": "乙", "note": ""}
    header = "name,note\n"
    quoted_text = header + '甲,A\n"中,文",B\n'

    def case(key: str, pool: CaseSet, full: str, rows: list[dict[str, str]], *,
             preview: str | None = None, nonempty: str | None = None,
             error: str | None = None) -> ReplayCase:
        inputs = {"full": full, "preview": preview if preview is not None else full,
                  "nonempty": nonempty if nonempty is not None else full}
        return ReplayCase(id=key, pool=pool, source="operator CSV pilot v1",
                          case=TrustedCase(name=key, inputs=inputs, rule=output_rule(rows)),
                          expected_error=error)

    cases = [
        case("quoted", "development", quoted_text, [first, second], preview=header + "甲,A\n"),
        case("plain", "regression", header + "甲,A\n", [first]),
        case("empty", "regression", header + "乙,\n", [empty], nonempty=header),
        case("bad-width", "regression", header + "a,b,c\n", [], error="native_exit"),
        case("reordered", "anchor", "note,name\nA,甲\nB,乙\n", [first, {"name": "乙", "note": "B"}]),
        case("unseen", "audit", header + '丙,"A,B"\n', [{"name": "丙", "note": "A,B"}]),
    ]
    def control(key: str, rows: list[dict[str, str]], *, passes: bool = False,
                changes: dict[str, str] | None = None) -> OracleControl:
        return OracleControl(id=key, case_id="quoted", output={"extract": {"value": rows}},
                             passes=passes, changes=changes or {})
    return EvolutionContract(version="pilot-v1", initial=initial, cases=cases, objective="offline_calls",
        editable_steps={"parse", "extract"}, max_rounds=12, max_stalled_rounds=6,
        controls=[control("correct", [first, second], passes=True), control("missing-row", [first]),
                  control("wrong-field", [first, empty]),
                  control("extra-file", [first, second], changes={"extra.txt": "unexpected"})])


class LocalRouter:
    """Fixed offline response exercising the normal pending-receipt path."""

    max_cost_usd = 0.4

    def __init__(self) -> None:
        self.calls = 0

    def decide(self, summary: str, matches: list[dict[str, object]]) -> tuple[str, Cost]:
        self.calls += 1
        return "DEFER", Cost(category="router_llm", input_tokens=12, output_tokens=2)


def open_runtime(control: Path, workspace: Path, router: LocalRouter,
                 *, clock: Callable[[], datetime] = utcnow) -> Runtime:
    sandbox = NativeSandbox()
    for program, _, _ in builtins():
        if program.manifest.id in {"native.csv", "native.json"}:
            sandbox.approve(program)
    return Runtime(home=control, workspace=workspace, sandbox=sandbox, route_model=router, clock=clock,
                   project_key="csv-pilot", environment=sandbox.fingerprint())


def register(rt: Runtime, context: TaskContext, program: Program, cases: list[TrustedCase]) -> None:
    rt.control.approve_program(program, cases=cases)
    rt.tool_create(CreateRequest(root_task_id=context.root_task_id, program=program), context=context)
    report = rt.tool_review(program.manifest.id, program.manifest.version, context=context)
    if isinstance(report, dict) or not report.passed:
        raise ATRError("pilot_admission", str(report))


def selected_output(rt: Runtime, ctx: TaskContext, case: ReplayCase, key: str,
                    expected: list[dict[str, str]]) -> tuple[str, str]:
    request = ExecuteRequest(root_task_id=ctx.root_task_id, mode="tool", tool_id=TOOL,
                             inputs=case.case.inputs)
    approved = rt.control.authorize_operation(ctx, request, business_key=key, rule=output_rule(expected))
    result = rt.execute(approved, context=ctx)
    if result.status != "succeeded":
        raise ATRError("pilot_execution", result.summary)
    return str(result.version), str(rt.output(result)["extract"]["value"][-1]["name"])


def budget_evidence(rt: Runtime, ctx: TaskContext, router: LocalRouter) -> Json:
    intent = Intent(root_task_id=ctx.root_task_id, summary="unclassifieddiagnosis")
    first = rt.control.authorize_route(ctx, intent, business_key="pilot-diagnosis")
    rt.route(first, context=ctx)
    rt.route(first, context=ctx)
    held = rt.ledger.report(ctx.root_task_id)["unsettled_reservations"]
    if len(held) != 1:
        raise ATRError("pilot_billing", "expected a single pending local receipt")
    blocked = None
    try:
        rt.ledger.reserve(ctx.root_task_id, router.max_cost_usd)
    except ATRError as exc:
        blocked = exc.code
    second = rt.control.authorize_route(ctx, intent, business_key="pilot-review")
    rt.route(second, context=ctx)
    receipt = Cost(category="router_llm", amount=0.2, provider="offline-fixture")
    for _ in range(2):
        rt.ledger.settle(held[0]["id"], receipt)
    settled = rt.ledger.report(ctx.root_task_id)
    return {"blocked": blocked, "provider_requests": router.calls, "source": "offline-fixture",
            "reserved_before_receipt": held[0]["maximum"], "settled_usd": settled["known_totals"]["USD"],
            "input_tokens": settled["input_tokens"], "output_tokens": settled["output_tokens"],
            "reserved_after_receipt": settled["unsettled_budget_usd"], "net_savings_usd": None}


def decision_examples() -> Json:
    pair = ReplayPair(case="controlled", baseline=True, candidate=True)
    variants: dict[str, dict[str, Any]] = {
        "auxiliary_only": {"baseline_calls": 3, "candidate_calls": 2},
        "protected_regression": {"candidate": False, "protected": True},
        "missing_evidence": {"candidate": None},
        "unauthorized_effect": {"unauthorized_effect": True},
    }
    return {key: decide_replay([pair.model_copy(update=change)])[0]
            for key, change in variants.items()}


def run_pilot(home: Path | None) -> Json:
    if home:
        home.mkdir(parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix="atr-evolution-", dir=home)).resolve()
    workspace = root / "workspace"
    workspace.mkdir()
    control = root / "control"
    router = LocalRouter()
    contract = pilot_contract()
    repair = Proposal(version="v2", step_inputs={"parse": csv_inputs("full")})
    with open_runtime(control, workspace, router) as rt:
        scope = ResourceScope(tool_actions={tool: ["create", "review", "rollback"]
                                            for tool in [TOOL, "native.csv", "native.json"]})
        ctx = rt.control.issue_task(scope=scope, budget_usd=0.6, max_calls=1000)
        for program, cases, _ in builtins():
            if program.manifest.id in scope.tool_actions:
                register(rt, ctx, program, cases)
        evo = Evolution(rt, ctx, contract)
        evo.configure()
        evo.begin("unpublished", ISSUE, repair)
        unregistered = evo.evaluate("unpublished")
        if unregistered["decision"] != "accepted":
            raise ATRError("pilot_evaluation", str(unregistered["classification"]))
        visible = any(hit["id"] == TOOL for hit in rt.registry.search(TOOL))
        register(rt, ctx, contract.initial, [evo.cases["plain"].case, evo.cases["empty"].case])
        evo.begin("repair", ISSUE, repair)
        partial = evo.sample("repair", "quoted", "baseline")
    with open_runtime(control, workspace, router) as rt:
        evo = Evolution(rt, ctx, contract)
        oracle = evo.oracle()
        quoted = evo.cases["quoted"]
        good = quoted.case.rule.checks[0].expected
        v1, before = selected_output(rt, ctx, quoted, "before", good[:1])
        evaluated = evo.evaluate("repair")
        original = Trial.model_validate(evaluated["samples"]["quoted"]["baseline"])
        fixed = Trial.model_validate(evaluated["samples"]["quoted"]["candidate"])
        evo.begin("regression", ISSUE, Proposal(version="v3", step_inputs={"parse": csv_inputs("nonempty")}))
        regressed = evo.evaluate("regression")
        reports_before = evo.issues()
        evo.evaluate("repair")
        once = reports_before == evo.issues()
        evo.begin("competitor", ISSUE, repair.model_copy(update={"version": "v4"}))
        evo.evaluate("competitor")
        evo.promote("repair")
        v2, after = selected_output(rt, ctx, quoted, "after", good)
        audit = evo.audit("repair")
        conflict = None
        try:
            evo.promote("competitor")
        except ATRError as exc:
            conflict = exc.code
        evo.begin("projection", ISSUE, Proposal(version="v5", step_inputs={"extract": {
            "operation": "select", "value": good[:1], "path": []}}))
        projection = evo.sample("projection", "quoted", "candidate")
        rt.tool_review(TOOL, "v1", action="rollback", context=ctx)
        restored, rolled_back = selected_output(rt, ctx, quoted, "rolled-back", good[:1])
        reopened = evo.observe_issue(ISSUE)
        budget = budget_evidence(rt, ctx, router)
        return {"control_home": str(control), "root_task_id": ctx.root_task_id,
                "oracle": oracle, "repair": evaluated, "regression": regressed, "audit": audit,
                "decisions": decision_examples(),
                "versions": {"unregistered_candidate_visible": visible, "before_promotion": v1,
                             "after_promotion": v2, "after_rollback": restored, "conflict": conflict},
                "outputs": {"before": before, "after": after, "rolled_back": rolled_back},
                "localization": {"parse_loss": first_divergent_step(fixed, original),
                    "projection_loss": first_divergent_step(fixed, projection),
                    "incomplete": first_divergent_step(fixed, projection.model_copy(update={"trace": []}))},
                "rounds": {"first_run_id": partial.run_id, "resumed_run_id": original.run_id,
                           "attempts": len(evo.issues()[0]["history"]), "reopened": reopened == "reopened",
                           "same_round_once": once}, "budget": budget}
