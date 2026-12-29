from pathlib import Path

from test_acceptance import runtime, sample

from atr.control.authority import BehaviorRule, ResourceScope, TrustedCase
from atr.evolution_pilot import register
from atr.models import Check, Intent


def test_router_filters_incompatible_output_contract(tmp_path: Path) -> None:
    with runtime(tmp_path) as rt:
        ctx = rt.control.issue_task(
            scope=ResourceScope(tool_actions={"project.sum": ["create", "review"]})
        )
        register(
            rt,
            ctx,
            sample(),
            [
                TrustedCase(
                    inputs={"numbers": [-1, 4]},
                    rule=BehaviorRule(checks=[Check(expected={"sum": 3})]),
                )
            ],
        )
        common = {
            "root_task_id": ctx.root_task_id,
            "tool_id": "project.sum",
            "summary": "sum",
            "inputs": {"numbers": [1]},
        }
        assert (
            rt.route(
                Intent(**common, output_schema=sample().manifest.output_schema), context=ctx
            ).decision
            == "REUSE"
        )
        route = rt.route(Intent(**common, output_schema={"type": "array"}), context=ctx)
        # An explicit mismatch has a definitive answer, unlike an ambiguous request.
        assert route.decision == "DIRECT"
        assert route.selected is None and route.model_calls == 0
        assert not rt.store.rows("SELECT id FROM runs WHERE review_run=0")
