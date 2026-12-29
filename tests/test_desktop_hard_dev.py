"""Grade the behavior of the submitted SQLite dashboard, including later regressions."""

from __future__ import annotations

import ast
from pathlib import Path

from scripts.desktop_hard_dev import task

DAILY = """
WITH recent AS (
    SELECT *, row_number() OVER (
        PARTITION BY tenant, item, attempt ORDER BY posted DESC, revision DESC
    ) AS seq
    FROM attempts WHERE posted <= ?3
)
SELECT tenant, model, day, count(*) AS attempts, sum(state='ok') AS successes,
       sum(max(0,input_tokens-cached_input_tokens)+output_tokens) AS net_tokens
FROM recent WHERE seq = 1 AND state <> 'void' AND day >= ?1 AND day < ?2
GROUP BY tenant,model,day ORDER BY tenant,model,day
"""
LOSSY = f"""
WITH daily AS ({DAILY}),
weight AS (
    SELECT d.*, sum(net_tokens) OVER (PARTITION BY tenant, model) AS n,
           coalesce((SELECT free_tokens FROM credits c WHERE c.tenant=d.tenant
                     AND c.model IS d.model),0) AS credit
    FROM daily d
),
bill AS (
    SELECT *, max(n-credit,0) AS b FROM weight
),
parts AS (
    SELECT *, cast(ifnull(b*net_tokens/n,0) AS integer) AS q,
           row_number() OVER (PARTITION BY tenant,model
                              ORDER BY b*net_tokens%n DESC,day) AS pos
    FROM bill
)
SELECT tenant,model,day,net_tokens,q+(pos<=b-sum(q) OVER (PARTITION BY tenant,model))
       AS billed_tokens
FROM parts ORDER BY tenant,model,day
"""


def _submit(folder: Path, daily: str = DAILY, charges: str = LOSSY) -> None:
    files = task()["files"]
    for name, body in files.items():
        (folder / name).write_bytes(body)
    tree = ast.parse(files["report.py"])
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
            key = node.targets[0].id
            if key in ("daily", "charges"):
                assert isinstance(node.value, ast.Call)
                assert isinstance(node.value.func, ast.Attribute)
                assert isinstance(node.value.func.value, ast.Call)
                node.value.func.value.args[0] = ast.Constant(daily if key == "daily" else charges)
    (folder / "report.py").write_text(ast.unparse(tree), encoding="utf8")


def test_original_dashboard_cannot_settle_the_new_ledger(tmp_path: Path) -> None:
    original = task()
    for name, body in original["files"].items():
        (tmp_path / name).write_bytes(body)
    checks = original["verify"](tmp_path, 2)
    assert checks["scope"]
    assert not checks["daily_public"] and not checks["charges_public"]


def test_reconcile_correct_dashboard_and_reject_wrong_revision(tmp_path: Path) -> None:
    _submit(tmp_path, charges=_initial_charges())
    check = task()["verify"]
    good = check(tmp_path, 1)
    assert all(good.values()) and good["daily_public"]
    _submit(tmp_path, DAILY.replace("revision DESC", "revision"), _initial_charges())
    bad = check(tmp_path, 1)
    assert not bad["daily_asof"]


def _initial_charges() -> str:
    target = ast.parse(task()["files"]["report.py"])
    return next(
        x.value
        for x in ast.walk(target)
        if isinstance(x, ast.Constant) and isinstance(x.value, str) and "billed_tokens" in x.value
    )


def test_public_pass_does_not_hide_lost_integer_precision(tmp_path: Path) -> None:
    _submit(tmp_path)
    check = task()["verify"](tmp_path, 2)
    assert check["charges_public"] and check["charges_ties"]
    assert not check["charges_large_days"]


def test_third_turn_grades_failure_cost_separately(tmp_path: Path) -> None:
    wrong = LOSSY.replace(
        "AS billed_tokens", "AS billed_tokens,0 AS failed_billed_tokens,0 AS ok_billed_tokens"
    )
    _submit(tmp_path, charges=wrong)
    check = task()["verify"](tmp_path, 3)
    assert check["charges_zero"] and check["daily_ties"]
    assert not check["charges_state_tie"]
    assert not check["charges_large_status"]


def test_wrong_scope_cannot_pass_on_correct_rows(tmp_path: Path) -> None:
    _submit(tmp_path, charges=_initial_charges())
    path = tmp_path / "report.py"
    path.write_text(path.read_text(encoding="utf8") + "\nraise SystemExit()\n", encoding="utf8")
    assert not task()["verify"](tmp_path, 1)["scope"]
