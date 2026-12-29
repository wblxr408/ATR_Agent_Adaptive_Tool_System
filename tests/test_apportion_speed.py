"""Real SQLite settlement over sparse, repeated, and independently billed inputs."""

import sqlite3
from contextlib import closing

import pytest

from atr.apportion import statement
from scripts.desktop_frontier_dev import SCHEMA, _cases, _expected, _grade, _replay


def query(nested: bool, *, integer_source: bool = False) -> str:
    source = """WITH details AS (
        SELECT batch, contract, project, model, contract_credit, project_credit,
               max(input_tokens - cached_input_tokens, 0) + output_tokens AS net_tokens
        FROM samples WHERE region=?1 AND batch>=?2 AND batch<?3 AND known=1
    ) SELECT * FROM ("""
    return (
        source
        + statement(
            "details",
            "batch,contract",
            "project",
            "net_tokens",
            "contract_credit",
            "billed_tokens",
            sparse_credit=True,
            integer_source=integer_source,
            subsplit=("model", "project_credit") if nested else None,
            nulls_last=nested,
        )
        + ")"
    )


@pytest.mark.parametrize("distinct", [False, True])
@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("integer_source", [False, True])
def test_settle_64_ledger_copies_within_read_budget(
    distinct: bool, nested: bool, integer_source: bool
) -> None:
    rows, params = _replay()
    ledger = [
        (i * len(rows) + r[0], r[1], r[2], f"{i}:{r[3]}" if distinct and i else r[3], *r[4:])
        for i in range(64)
        for r in rows
    ]
    expected = _expected((ledger, params), "models" if nested else "projects")
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(SCHEMA)
        db.executemany("INSERT INTO samples VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", ledger)
        db.execute("PRAGMA query_only=ON")
        # Allow for planner differences while ruling out repeated raw-ledger grouping.
        remaining = (9000 if distinct else 6000) if nested else (5000 if distinct else 4000)
        if integer_source:
            remaining = (6500 if distinct else 3500) if nested else (3700 if distinct else 2800)

        def interrupt() -> int:
            nonlocal remaining
            remaining -= 1
            return int(remaining < 0)

        db.set_progress_handler(interrupt, 1000)
        actual = db.execute(query(nested, integer_source=integer_source), params).fetchall()
        assert actual == expected
        assert all(type(n) is int for row in actual for n in row[-2:])


@pytest.mark.parametrize("integer_source", [False, True])
def test_subsplit_rounds_before_rebate_and_rejects_raw_conflicts(integer_source: bool) -> None:
    statement_sql = query(True, integer_source=integer_source)
    for label, ledger in _cases().items():
        assert _grade(ledger, statement_sql, "models"), label


@pytest.mark.parametrize("integer_source", [False, True])
def test_nested_amounts_reject_ambiguous_or_noninteger_bills(integer_source: bool) -> None:
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE ledger(k, g, j, x, d, e)")
        db.executemany(
            "INSERT INTO ledger VALUES(?,?,?,?,?,?)",
            [
                (None, None, None, 5, 2, 1),
                (None, None, "", 5, None, 1),
                ("one", "two", None, 1, None, None),
            ],
        )
        sql = statement(
            "ledger",
            "k",
            "g",
            "x",
            "d",
            "b",
            sparse_credit=True,
            subsplit=("j", "e"),
            nulls_last=True,
            integer_source=integer_source,
        )
        assert db.execute(sql).fetchall() == [
            (None, None, "", 5, 4),
            (None, None, None, 5, 3),
            ("one", "two", None, 1, 1),
        ]
        for extra in [
            (1, 1, 1),
            (1, 2, 0),
            (1, -1, 1),
            (1, 2, -1),
            (1.0, 2, 1),
            (1, 2, 1.25),
            (1, 2.5, 1),
        ]:
            db.execute("INSERT INTO ledger VALUES(NULL,NULL,'extra',?,?,?)", extra)
            assert db.execute(sql).fetchall() == []
            db.execute("DELETE FROM ledger WHERE j='extra'")


def test_subsplit_declarations_and_integer_contract_are_explicit() -> None:
    args = ("items", "region", "item", "qty", "allowance", "paid")
    with pytest.raises(ValueError):
        statement(*args, integer_source=True)
    with pytest.raises(ValueError):
        statement(*args, subsplit=("child", "credit"))
    for child in (("item", "credit"), ("bin", "qty"), ("bin", "bin"), ("bin", "a + b")):
        with pytest.raises(ValueError):
            statement(*args, sparse_credit=True, subsplit=child)


def test_after_cte_requires_real_columns_even_for_one_parameterized_group(tmp_path) -> None:
    from test_workbench import invoke

    args = ("details", "region", "item", "qty", "2", "paid")
    result = invoke(tmp_path, "split", *args, "--after-cte")
    assert result.returncode == 0, result.stderr
    fragment = result.stdout.decode("utf-8")
    prefix = "WITH RECURSIVE details(region,item,qty) AS (VALUES(?1,'a',7),(?1,'b',5))"
    with closing(sqlite3.connect(":memory:")) as db:
        assert db.execute(prefix + fragment, ("west", 3)).fetchall() == [
            ("west", "a", 7, 5),
            ("west", "b", 5, 4),
        ]
        for column in ("item", "region", "qty"):
            with pytest.raises(sqlite3.OperationalError):
                db.execute(prefix.replace(column, "missing") + fragment, ("west", 3)).fetchall()
