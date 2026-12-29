"""Exercise versioned enrollment, protected spend, and integral settlement via the grader."""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

import pytest


@pytest.fixture
def experiment(tmp_path: Path) -> dict[str, Any]:
    from scripts.desktop_scale_dev import task

    data = task()
    for name, body in data["files"].items():
        (tmp_path / name).write_bytes(body)
    return data


def test_original_export_does_not_reconcile(experiment: dict[str, Any], tmp_path: Path) -> None:
    rows = experiment["verify"](tmp_path, 1)
    assert rows["scope"] and not rows["usage_public"] and not rows["usage_window"]


def _replace(tmp_path: Path, **queries: str) -> None:
    path = tmp_path / "dashboard.py"
    tree = ast.parse(path.read_bytes())
    for assign in ast.walk(tree):
        if isinstance(assign, ast.Assign) and isinstance(assign.targets[0], ast.Name):
            key = assign.targets[0].id
            if key in queries:
                call = assign.value
                assert isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
                assert isinstance(call.func.value, ast.Call)
                call.func.value.args[0] = ast.Constant(queries[key])
    path.write_text(ast.unparse(tree), encoding="utf8")


USAGE = """
WITH history AS (
    SELECT *, lag(input_tokens) OVER w AS i, lag(cached_input_tokens) OVER w AS c,
           lag(output_tokens) OVER w AS o
    FROM samples WHERE client=?1 AND known=1
    WINDOW w AS (PARTITION BY source ORDER BY timestamp,item)
), firsts AS (
    SELECT *, (i IS NULL OR i>input_tokens OR c>cached_input_tokens OR o>output_tokens) AS reset,
           (SELECT pool FROM seats e WHERE e.source=h.source AND e.since<=h.timestamp
            ORDER BY e.since DESC, e.version DESC LIMIT 1) AS pool
    FROM history h WHERE timestamp>=?2 AND timestamp<?3
)
SELECT pool,model,count(*) AS requests,
       SUM(max(0,(input_tokens-CASE WHEN reset THEN 0 ELSE i END)
              -(cached_input_tokens-CASE WHEN reset THEN 0 ELSE c END))) AS fresh_input,
       SUM(output_tokens-CASE WHEN reset THEN 0 ELSE o END) AS output_tokens
FROM firsts GROUP BY pool,model ORDER BY pool,model
"""
LOSSY = f"""
WITH usage AS ({USAGE}),
budget AS (
  SELECT u.*,sum(fresh_input) OVER (PARTITION BY u.pool) AS n,
         coalesce(c.allowance,0) AS allowance
  FROM usage u LEFT JOIN coupons c ON c.pool IS u.pool
), rounded AS (
  SELECT *,max(n-allowance,0) AS b FROM budget
), ranked AS (
  SELECT *, CAST(ifnull(b*fresh_input/n,0) AS integer) AS q,
         row_number() OVER (PARTITION BY pool ORDER BY b*fresh_input%n DESC,model) AS rn
  FROM rounded
)
SELECT pool,model,fresh_input+output_tokens AS net_tokens,
       output_tokens+q+(rn<=b-sum(q) OVER (PARTITION BY pool)) AS billed_tokens
FROM ranked ORDER BY pool,model
"""


def test_cross_period_rebuild_and_missing_reset(experiment: dict[str, Any], tmp_path: Path) -> None:
    _replace(tmp_path, usage=USAGE)
    check = experiment["verify"](tmp_path, 1)
    assert check["usage_public"] and all(check.values())
    _replace(tmp_path, usage=USAGE.replace("OR c>cached_input_tokens", ""))
    assert not experiment["verify"](tmp_path, 1)["usage_cache_reset"]


def test_hidden_bills_detect_rounding_after_public_success(
    experiment: dict[str, Any], tmp_path: Path
) -> None:
    _replace(tmp_path, usage=USAGE, charges=LOSSY)
    check = experiment["verify"](tmp_path, 2)
    assert check["charges_public"] and check["charges_zero"] and check["charges_tie"]
    assert not check["charges_wide"]
    assert all(v for k, v in check.items() if k.startswith("usage_"))


def test_scope_and_query_authorization(experiment: dict[str, Any], tmp_path: Path) -> None:
    _replace(tmp_path, usage=USAGE, charges="DELETE FROM samples")
    result = experiment["verify"](tmp_path, 2)
    assert result["usage_public"] and not result["charges_public"]
    path = tmp_path / "dashboard.py"
    path.write_text(path.read_text(encoding="utf8") + "\nraise RuntimeError()\n", encoding="utf8")
    assert not experiment["verify"](tmp_path, 2)["scope"]
