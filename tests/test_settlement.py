from pathlib import Path

from test_acceptance import runtime
from test_proxies import EvidenceAdapter, research_program

from atr.control.authority import AdapterGrant, BehaviorRule, ResourceScope, TrustedCase
from atr.models import Check, Cost, ExecuteRequest, ExecutionResult, Settings
from atr.policy import Policy


def test_actual_receipt_settles_once_replaces_unknown_and_releases_budget(tmp_path: Path) -> None:
    class UnknownBilling(EvidenceAdapter):
        max_cost_usd = .75

        def call(self, inputs, **kwargs):
            response = super().call(inputs, **kwargs)
            response.costs = [Cost(category="external_api")]
            return response

    adapter = UnknownBilling()
    with runtime(tmp_path, settings=Settings(max_task_cost=1),
                 policy=Policy(network_capabilities=["research"]),
                 adapters={"research": adapter}) as rt:
        context = rt.control.issue_task(scope=ResourceScope(adapters=["research"]))
        task = context.root_task_id
        program = research_program()
        rule = BehaviorRule(
            checks=[Check(expected_path="fact_status", expected="unknown")],
            adapter_calls=[AdapterGrant(capability="research", inputs={})],
        )
        rt.control.approve_program(program, cases=[TrustedCase(rule=rule)])

        def execute(key: str) -> ExecutionResult:
            request = ExecuteRequest(root_task_id=task, program=program)
            approved = rt.control.authorize_operation(context, request, business_key=key, rule=rule)
            return rt.execute(approved, context=context)

        assert execute("first").status == "succeeded"
        assert execute("before-settlement").error_code == "cost_budget"
        reservation = rt.ledger.report(task)["unsettled_reservations"][0]["id"]
        receipt = Cost(category="external_api", amount=.1, billing_ref="actual-receipt")
        rt.ledger.settle(reservation, receipt)
        rt.ledger.settle(reservation, receipt)
        assert rt.ledger.report(task)["known_totals"]["USD"] == .1
        assert execute("after-settlement").status == "succeeded"
        assert adapter.calls == 2
