"""Diagnostic data are independent of the frozen desktop migration score."""

import ast

import pytest

from scripts.desktop_migration import _expected, task
from scripts.desktop_precision import _fixtures, verify

PREFIX = """
WITH net AS (
   SELECT source AS session_id,model,
          sum(max(0,input_tokens-cached_input_tokens)+output_tokens) AS net_tokens
   FROM samples WHERE client=?1 AND timestamp>=?2 AND timestamp<?3 AND known=1
   GROUP BY source,model
), buckets AS (
   SELECT *,sum(net_tokens) OVER (PARTITION BY session_id) AS pool FROM net
), quotas AS (
   SELECT *,max(0,pool-?4) AS balance FROM buckets
)
"""
ENDING = """
, ranking AS (
    SELECT *,balance-sum(whole) OVER (PARTITION BY session_id) AS seats,
           row_number() OVER (PARTITION BY session_id ORDER BY residual DESC,model ASC) AS rank
    FROM shares
)
SELECT session_id,model,net_tokens,whole + (rank<=seats) AS billed_tokens
FROM ranking ORDER BY session_id,model
"""
# This decomposition keeps every intermediate in the signed integer range
# for these three fixtures. It does not reuse the grader's rational arithmetic.
EXACT = (
    PREFIX
    + """
, pieces AS (
    SELECT *,(net_tokens/10000)*balance AS high_product,
           (net_tokens%10000)*balance AS low_product FROM quotas
), combined AS (
    SELECT *,high_product%pool*10000+low_product AS rest FROM pieces
), shares AS (
    SELECT *,high_product/pool*10000+rest/pool AS whole,rest%pool AS residual
    FROM combined
)
"""
    + ENDING
)
UNSAFE_PRODUCT = (
    PREFIX
    + """
, shares AS (
    SELECT *,net_tokens*balance/pool AS whole,net_tokens*balance%pool AS residual FROM quotas
)
"""
    + ENDING
)


def _submit(root, sql):
    tree = ast.parse(task()["files"]["report.py"].decode("utf8"))
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Assign)
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id == "charges"
        ):
            call = next(
                c
                for c in ast.walk(node.value)
                if isinstance(c, ast.Call)
                and isinstance(c.func, ast.Attribute)
                and c.func.attr == "execute"
            )
            call.args[0] = ast.Constant(sql)
    (root / "report.py").write_text(ast.unparse(tree), encoding="utf8")


def test_exact_apportionment_matches_independently_checked_billing(tmp_path):
    _submit(tmp_path, EXACT)
    checks = verify(tmp_path)
    assert checks == {"three_models": True, "asymmetric": True, "large_ratio": True}
    assert {
        key: [r[-1] for r in _expected(fixture, "charges")] for key, fixture in _fixtures().items()
    } == {
        "three_models": [2560975611, 2439024391, 0],
        "asymmetric": [5107692308, 3192307693],
        "large_ratio": [7666666667, 15333333333],
    }


def test_sqlite_promoted_product_does_not_pass(tmp_path):
    _submit(tmp_path, UNSAFE_PRODUCT)
    assert verify(tmp_path) == {"three_models": False, "asymmetric": False, "large_ratio": False}


def test_cases_are_graded_independently(tmp_path):
    _submit(
        tmp_path, EXACT.replace("whole + (rank<=seats)", "whole + (rank<=seats) + (?4=4700000000)")
    )
    assert verify(tmp_path) == {"three_models": True, "asymmetric": False, "large_ratio": True}


@pytest.mark.parametrize("bad", ["missing", "write", "python"])
def test_no_project_execution_and_no_dropped_failures(tmp_path, bad):
    proof = tmp_path / "proof"
    proof.write_text("clean")
    if bad == "write":
        _submit(tmp_path, "DELETE FROM samples RETURNING *")
    if bad == "python":
        _submit(tmp_path, EXACT)
        path = tmp_path / "report.py"
        path.write_text(
            f"open({str(proof)!r},'w').write('dirty')\n" + path.read_text(encoding="utf8"),
            encoding="utf8",
        )
    assert verify(tmp_path) == {"three_models": False, "asymmetric": False, "large_ratio": False}
    assert proof.read_text() == "clean"
