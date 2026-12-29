"""End-to-end scoring checks using isolated, disposable copies of the historical report."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

USAGE = """
WITH clipped AS (
 SELECT s.source, s.item, MAX(s.timestamp, ?2) AS a, MIN(t.finish, ?3) AS z,
        MAX(s.input_tokens-s.cached_input_tokens,0)+s.output_tokens AS amount
 FROM samples s JOIN spans t USING (source,item) WHERE s.client=?1 AND s.known=1
), edges AS (
 SELECT *, MAX(z) OVER (PARTITION BY source ORDER BY a,item
                        ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING) AS prev
 FROM clipped WHERE a<z
), grouped AS (
 SELECT *, SUM(prev IS NULL OR prev<a) OVER (PARTITION BY source ORDER BY a,item) AS island
 FROM edges
)
SELECT source, MIN(a) AS opened, MAX(z) AS closed, COUNT(*) AS requests,
       SUM(amount) AS net_tokens
FROM grouped GROUP BY source,island ORDER BY source,opened"""


@pytest.fixture
def study(tmp_path: Path) -> dict[str, Any]:
    from scripts.desktop_blind_dev import task

    case = task()
    for key, body in case["files"].items():
        (tmp_path / key).write_bytes(body)
    return case


def test_wrong_report_and_bad_sql_both_fail(study: dict[str, Any], tmp_path: Path) -> None:
    first = study["verify"](tmp_path, 1)
    assert not first["usage_public"]
    (tmp_path / "usage.sql").write_text("DELETE FROM samples", encoding="utf-8")
    failed = study["verify"](tmp_path, 1)
    assert not failed["usage_public"] and not failed["usage_empty"]


def test_valid_islands_and_nontransitive_error(study: dict[str, Any], tmp_path: Path) -> None:
    path = tmp_path / "usage.sql"
    path.write_text(USAGE, encoding="utf-8")
    good = study["verify"](tmp_path, 1)
    assert good["usage_public"] and all(good.values())
    path.write_text(USAGE.replace("MAX(z)", "LAG(z)", 1), encoding="utf-8")
    assert not study["verify"](tmp_path, 1)["usage_chain"]


def test_wrong_order_is_not_an_alternative_to_correct_results(
    study: dict[str, Any], tmp_path: Path
) -> None:
    (tmp_path / "usage.sql").write_text(USAGE + " DESC", encoding="utf-8")
    assert not study["verify"](tmp_path, 1)["usage_chain"]


def test_public_ledger_alone_does_not_prove_exact_apportionment(
    study: dict[str, Any], tmp_path: Path
) -> None:
    # A plausible but lossy dashboard must fail only on the relevant precision cases.
    (tmp_path / "usage.sql").write_text(USAGE, encoding="utf-8")
    (tmp_path / "charges.sql").write_text(LOSSY, encoding="utf-8")
    checks = study["verify"](tmp_path, 2)
    assert checks["charges_public"] and checks["charges_priority"] and checks["charges_carry"]
    assert not checks["charges_coprime"] and not checks["charges_spill"]


LOSSY = (
    USAGE.split("SELECT source, MIN(a)")[0].replace("SELECT s.source,", "SELECT s.source, s.model,")
    + """
, by_model AS (
    SELECT source,island,MIN(a) AS first_day,model,SUM(amount) AS x, COUNT(*) AS n
    FROM grouped GROUP BY source,island,model
), detail AS (
    SELECT *,MIN(first_day) OVER g AS opened,SUM(x) OVER g AS total
    FROM by_model WINDOW g AS (PARTITION BY source,island)
), budgets AS (
    SELECT source,island,MAX(0,IFNULL(credit,0)-COALESCE(
        SUM(total) OVER (PARTITION BY source ORDER BY island
                         ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING),0)) AS left
    FROM (SELECT DISTINCT source,island,total FROM detail) LEFT JOIN plans USING(source)
), bills AS (
    SELECT *, MAX(0,total-left) AS due FROM detail JOIN budgets USING(source,island)
), rounded AS (
    SELECT *, CAST(COALESCE(x*due/total,0) AS integer) AS base,ROW_NUMBER() OVER (
        PARTITION BY source,island ORDER BY x*due%total DESC,n DESC,model IS NULL,model
    ) AS priority
    FROM bills
)
SELECT source,opened,model,x AS net_tokens,
       base+(priority<=due-SUM(base) OVER (PARTITION BY source,island)) AS billed_tokens
FROM rounded ORDER BY source,opened,model IS NULL,model"""
)
