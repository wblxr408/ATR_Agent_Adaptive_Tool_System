"""Exercise exact 64-bit invoices under the desktop screen's execution budget."""

from atr.apportion import statement
from scripts.desktop_frontier_dev import _grade, _replay
from scripts.desktop_ledger_acceptance import _COPIES, _layouts


def test_big_credit_arithmetic_within_reference_project_budget() -> None:
    query = """WITH RECURSIVE detail AS (
        SELECT batch,contract,project,
               MAX(0,input_tokens-cached_input_tokens)+output_tokens AS net_tokens,
               contract_credit
        FROM samples WHERE region=?1 AND known=1 AND batch>=?2 AND batch<?3
    )""" + statement(
        "detail",
        "batch,contract",
        "project",
        "net_tokens",
        "contract_credit",
        "billed_tokens",
        after_cte=True,
        sparse_credit=True,
        integer_source=True,
    )
    size = len(_replay()[0])
    steps = {}
    for layout, (rows, params) in _layouts():
        if layout in ("mixed_wide", "late_conflict"):
            meter = {}
            screen = rows[: 4 * size] + rows[_COPIES * size :]
            assert _grade((screen, params), query, "projects", meter=meter)
            steps[layout] = meter["vm_steps_estimate"]
    # Reference I: 1,166,000 instructions for the mixed project bill. Keep
    # its measured budget for both that bill and the extra conflict row.
    assert set(steps) == {"mixed_wide", "late_conflict"}
    assert max(steps.values()) <= 1_166_000, steps
