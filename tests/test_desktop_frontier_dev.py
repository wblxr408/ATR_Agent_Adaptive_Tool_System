"""Check deployed SQLite reports with independent hand-settled ledgers."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest

from atr.apportion import statement


@pytest.fixture
def case(tmp_path: Path) -> dict[str, Any]:
    from scripts.desktop_frontier_dev import task

    data = task()
    for key, body in data["files"].items():
        (tmp_path / key).write_bytes(body)
    return data


def test_old_export_fails_both_actual_deployments(case: dict[str, Any], tmp_path: Path) -> None:
    result = case["verify"](tmp_path, 2)
    assert result.get("scope") and not result["projects_public"] and not result["models_public"]


def _reports(model_null_last: bool = True) -> tuple[str, str]:
    projects = statement(
        "basis", "batch,contract", "project", "net_tokens", "allowance", "billed_tokens"
    )
    models = statement(
        "weights", "batch,contract,project", "ord", "net_tokens", "allowance", "billed_tokens"
    )
    prefix = f"""WITH raw AS MATERIALIZED (
        SELECT *,max(0,input_tokens-cached_input_tokens)+output_tokens AS n
        FROM samples WHERE known=1 AND region=?1 AND batch>=?2 AND batch<?3
    ), basis AS (
        SELECT batch,contract,project,sum(n) AS net_tokens,
        ifnull(max(max(contract_credit)) OVER(PARTITION BY batch,contract),0) AS allowance
        FROM raw GROUP BY batch,contract,project
    ), bills AS MATERIALIZED ({projects}),
    bad AS (SELECT 1 FROM raw GROUP BY batch,contract HAVING count(distinct contract_credit)>1)
    """
    detail = f""", m AS MATERIALIZED (
        SELECT batch,contract,project,model,sum(n) AS net_tokens,
          row_number() OVER (PARTITION BY batch,contract,project ORDER BY
            {"model IS NULL," if model_null_last else ""}model) AS ord,
          ifnull(max(max(project_credit)) OVER(PARTITION BY batch,contract,project),0) AS addon
        FROM raw GROUP BY batch,contract,project,model
    ), weights AS (
        SELECT m.batch,m.contract,m.project,m.ord,m.net_tokens,
          b.net_tokens-max(0,b.billed_tokens-m.addon) AS allowance
        FROM m JOIN bills b ON m.batch=b.batch AND m.contract IS b.contract AND m.project IS b.project
    ), detail AS ({models})
    SELECT m.batch,m.contract,m.project,m.model,m.net_tokens,d.billed_tokens
    FROM m JOIN detail d ON m.batch=d.batch AND m.contract IS d.contract
      AND m.project IS d.project AND m.ord=d.ord
    WHERE NOT EXISTS (SELECT 1 FROM bad) AND NOT EXISTS (
      SELECT 1 FROM raw GROUP BY batch,contract,project HAVING count(distinct project_credit)>1)
    ORDER BY m.batch,m.contract,m.project,m.model IS NULL,m.model
    """
    return (
        prefix + "SELECT * FROM bills WHERE NOT EXISTS (SELECT 1 FROM bad) ORDER BY 1,2,3",
        prefix + detail,
    )


def test_upgrade_each_report_and_catch_model_tie_regression(
    case: dict[str, Any], tmp_path: Path
) -> None:
    projects, models = _reports()
    (tmp_path / "projects.sql").write_text(projects, encoding="utf8")
    first = case["verify"](tmp_path, 1)
    assert first.get("projects_public") and all(first.values())
    (tmp_path / "models.sql").write_text(_reports(False)[1], encoding="utf8")
    partial = case["verify"](tmp_path, 2)
    assert partial["projects_ties"] and not partial["models_ties"]
    (tmp_path / "models.sql").write_text(models, encoding="utf8")
    final = case["verify"](tmp_path, 2)
    assert final["models_public"] and all(final.values()), [k for k, v in final.items() if not v]


def test_generated_query_settles_raw_rows_without_collapsing_sparse_credits(tmp_path: Path) -> None:
    from test_workbench import invoke

    from scripts.desktop_frontier_dev import _cases, _grade, _replay

    query = invoke(
        tmp_path,
        "split",
        "raw",
        "batch,contract",
        "project",
        "net_tokens",
        "contract_credit",
        "billed_tokens",
        "--sparse-credit",
    )
    assert query.returncode == 0, query.stderr
    sql = (
        """WITH raw AS (
        SELECT batch,contract,project,
               max(input_tokens-cached_input_tokens,0)+output_tokens AS net_tokens,
               contract_credit
        FROM samples WHERE region=?1 AND batch>=?2 AND batch<?3 AND known=1
    ) SELECT * FROM ("""
        + query.stdout.decode()
        + ")"
    )
    for name, ledger in dict(_cases(), public=_replay()).items():
        assert _grade(ledger, sql, "projects"), name


def test_integer_delivery_not_just_conservation() -> None:
    from scripts.desktop_frontier_dev import _cases, _grade

    # Even an exact total of one token is ambiguous with floating point.
    # The extra token belongs to the largest model, which sorts last.
    sql = """
        SELECT batch,contract,project,model,input_tokens AS net_tokens,
          (ROW_NUMBER() OVER (ORDER BY input_tokens DESC,model IS NULL,model)=1) AS billed_tokens
        FROM samples WHERE region=?1 AND batch>=?2 AND batch<?3
        ORDER BY model IS NULL,model
    """
    fixture = _cases()["wide_models"]
    assert _grade(fixture, sql, "models")
    lossy = sql.replace("input_tokens DESC", "CAST(input_tokens AS REAL) DESC")
    assert not _grade(fixture, lossy, "models")
    assert not _grade(fixture, sql.replace("=1) AS", "=1)*1.0 AS"), "models")


def test_rounding_before_rebate_and_distinct_invalidations() -> None:
    from scripts.desktop_frontier_dev import _cases, _expected

    cases = _cases()
    # Due 13 on weights 8, 4 and 5 gives 6, 3 and 4. The project
    # allowances 1, 6 and 0 then leave separate balances of 5, 0 and 4.
    assert _expected(cases["nested"], "models") == [
        ("2025-02", "C", "a", "x", 3, 2),
        ("2025-02", "C", "a", "y", 5, 3),
        ("2025-02", "C", "b", "x", 4, 0),
        ("2025-02", "C", "c", "x", 3, 2),
        ("2025-02", "C", "c", "z", 2, 2),
    ]
    assert _expected(cases["project_conflict"], "projects") == [
        ("2025-02", "C", None, 11, 10),
        ("2025-02", "valid", "a", 8, 7),
    ]
    assert _expected(cases["project_conflict"], "models") == []
    for name in ("projects", "models"):
        assert _expected(cases["contract_conflict"], name) == []


@pytest.mark.parametrize(
    "sql",
    [
        "DELETE FROM samples WHERE region=?1 AND batch>=?2 AND batch<?3",
        "SELECT ?1,?2,?3 FROM sqlite_schema",
        "SELECT ?1,?2,?3 FROM sqlite_master",
        "SELECT ?1,?2,?3 FROM json_each('[1]')",
        "WITH RECURSIVE x(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM x) SELECT ?1,?2,?3,sum(i) FROM x",
    ],
)
def test_sql_stays_read_only_and_bounded(sql: str) -> None:
    from scripts.desktop_frontier_dev import _cases, _grade

    with pytest.raises(sqlite3.DatabaseError):
        _grade(_cases()["filters"], sql, "projects")


def test_frozen_attempt_retains_first_turn_failure_after_repair(tmp_path: Path) -> None:
    from scripts.desktop_study import capture, grade, prepare

    entry = prepare(tmp_path, "frontier_dev")
    directory = entry["dir"]
    capture(tmp_path, directory, 1)
    projects, models = _reports()
    (tmp_path / directory / "projects.sql").write_text(projects, encoding="utf8")
    (tmp_path / directory / "models.sql").write_text(models, encoding="utf8")
    capture(tmp_path, directory, 2)
    report = grade(tmp_path, directory, "frontier_dev", {}, 1)
    assert [turn["passed"] for turn in report["by_turn"]] == [False, True]
    assert not report["checks"]["1.projects_public"] and report["checks"]["2.projects_public"]
