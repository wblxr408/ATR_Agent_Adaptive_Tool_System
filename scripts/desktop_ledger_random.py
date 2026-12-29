"""Replay deterministic two-level ledger tests and emit counts only."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from random import Random
from typing import Any

from atr.apportion import statement
from scripts.desktop_frontier_dev import PARAMS, SCHEMA, Ledger, _expected

SEED = 1619
LIMIT = 2**63 - 1


def _generate(rng: Random) -> Ledger:
    rows: list[tuple[Any, ...]] = []
    for contract in (None, "", "alpha", "日常"):
        cap = rng.choice([0, 100, 10000, LIMIT])
        parts = rng.sample([None, "", "A", "b", "Ω", "甲"], rng.randrange(1, 7))
        credit = rng.choice([0, None, rng.randint(0, cap), LIMIT])
        for project in parts:
            rebate = rng.choice([0, None, rng.randint(0, cap), 1])
            for model in rng.sample([None, "", "Ω", "A", "X", "😀"], rng.randrange(1, 7)):
                for _ in range(rng.randrange(1, 4)):
                    qty = rng.randint(0, cap)
                    cap -= qty
                    rows.append(
                        (
                            len(rows) + 1,
                            PARAMS[0],
                            PARAMS[1],
                            contract,
                            project,
                            model,
                            1,
                            qty,
                            0,
                            0,
                            credit if rng.randrange(4) == 0 else None,
                            rebate if rng.randrange(4) == 0 else None,
                        )
                    )
    return rows, PARAMS


def _query(report: str, typed: bool) -> str:
    nested = report == "models"
    split = statement(
        "details",
        "batch,contract",
        "project",
        "net_tokens",
        "contract_credit",
        "billed_tokens",
        sparse_credit=True,
        integer_source=typed,
        subsplit=("model", "project_credit") if nested else None,
        nulls_last=nested,
    )
    return f"""WITH details AS (
 SELECT batch,contract,project,model,MAX(input_tokens-cached_input_tokens,0)+output_tokens AS net_tokens,
        contract_credit, project_credit
 FROM samples WHERE region=?1 AND batch>=?2 AND batch<?3 AND known=1
 ) SELECT * FROM ({split})"""


def run(groups: int = 256) -> dict[str, Any]:
    rng = Random(SEED)
    queries = [
        (name, report, _query(report, typed))
        for report in ("projects", "models")
        for name, typed in (("strict", False), ("integer_source", True))
    ]
    cases = []
    row_count = passed = 0
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(SCHEMA)
        for ident in range(groups):
            ledger = _generate(rng)
            rows, params = ledger
            db.execute("DELETE FROM samples")
            db.executemany("INSERT INTO samples VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", rows)
            # Exact rational apportionment and tie ordering are independent of generated SQL.
            expected = {r: _expected(ledger, r) for r in ("projects", "models")}
            results = []
            for mode, report, sql in queries:
                actual = db.execute(sql, params).fetchall()
                ok = actual == expected[report] and all(
                    type(v) is int for r in actual for v in r[-2:]
                )
                results.append(
                    dict(
                        mode=mode,
                        report=report,
                        rows=len(actual),
                        expected=len(expected[report]),
                        passed=ok,
                    )
                )
                row_count += len(actual)
                passed += ok
            cases.append(
                dict(
                    group=ident,
                    input_rows=len(rows),
                    passed=all(r["passed"] for r in results),
                    results=results,
                )
            )
    return dict(
        seed=SEED,
        sqlite=sqlite3.sqlite_version,
        groups=groups,
        checks=groups * len(queries),
        passed=passed,
        output_rows=row_count,
        cases=cases,
    )


if __name__ == "__main__":
    result = run()
    print(json.dumps(result, allow_nan=False, indent=2))
    raise SystemExit(int(result["checks"] != result["passed"]))
