"""The generated statement is consumed by SQLite, with arbitrary identifiers."""

import sqlite3
from contextlib import closing
from fractions import Fraction
from random import Random

import pytest
from test_workbench import invoke

from atr.apportion import statement


@pytest.mark.parametrize("sparse", [False, True])
def test_mixed_ledger_settles_within_half_a_million_vm_steps(sparse: bool) -> None:
    query = statement(
        "usage", "batch,account", "item", "qty", "allowance", "paid", sparse_credit=sparse
    )
    rows = [(0, i, k, 2_000_001, 1) for i in range(256) for k in (1, 2)]
    expected = [(0, i, k, 2_000_001, 2_000_002 - k) for i in range(256) for k in (1, 2)]
    # The last group straddles the integer-product boundary. The remainders
    # for items 1 and 3 differ by exactly one, so item 1 gets the final unit.
    top = 2**63 - 1
    half = top // 2
    for x, y in ((0, 0), (1, 1), (2, 1), (3, 1), (top - 6, half - 3)):
        rows.append((1, 0, x, x, half + 1))
        expected.append((1, 0, x, x, y))
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE usage(batch,account,item,qty,allowance)")
        db.executemany("INSERT INTO usage VALUES(?,?,?,?,?)", rows)
        budget = 500

        def halt() -> int:
            nonlocal budget
            budget -= 1
            return int(budget <= 0)

        db.set_progress_handler(halt, 1000)
        result = db.execute(query).fetchall()
        assert result == expected and all(type(row[-1]) is int for row in result)


def test_detail_rows_share_one_sparse_credit_and_round_after_aggregation() -> None:
    args = ("items", "k,month", "item", "weight", "free", "paid")
    sql = statement(*args, nulls_last=True, sparse_credit=True)
    top = 2**63 - 1
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE items(k, month, item, weight, free)")
        assert db.execute(sql).fetchall() == []
        db.executemany(
            "INSERT INTO items VALUES(?,?,?,?,?)",
            [
                (None, "A", None, 1, 1),
                (None, "A", None, 1, 1),
                (None, "A", "", 2, None),
                (None, "B", "m", 5, None),
                (None, "B", "m", 7, None),
                ("", "A", None, 0, top),
                ("", "A", "", 0, None),
                ("", "B", "a", top // 2, None),
                ("", "B", "z", top // 2, top - 1),
                ("", "B", "z", 1, None),
            ],
        )
        assert db.execute(statement(*args)).fetchall() == []
        assert db.execute(sql).fetchall() == [
            (None, "A", "", 2, 2),
            (None, "A", None, 2, 1),
            (None, "B", "m", 12, 12),
            ("", "A", "", 0, 0),
            ("", "A", None, 0, 0),
            ("", "B", "a", top // 2, 0),
            ("", "B", "z", top // 2 + 1, 1),
        ]
        # Conflicting declarations on different parts also invalidate other groups.
        db.execute("INSERT INTO items VALUES(NULL,'A','other',0,2)")
        assert db.execute(sql).fetchall() == []


@pytest.mark.parametrize(
    "weight,credit",
    [
        (2, 3),
        (1, 0),
        (1, -1),
        (1, "2"),
        (1, 2.0),
        (1, b"2"),
        (-1, None),
        (None, None),
        (1.0, None),
        ("1", None),
        (b"1", None),
    ],
)
def test_invalid_detail_suppresses_otherwise_valid_bill(weight: object, credit: object) -> None:
    sql = statement("items", "region", "item", "qty", "allowance", "paid", sparse_credit=True)
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE items(region, item, qty, allowance)")
        db.executemany(
            "INSERT INTO items VALUES(?,?,?,?)",
            [(1, "a", 4, 2), (1, "a", 3, None), (2, "b", 8, None)],
        )
        assert db.execute(sql).fetchall() == [(1, "a", 7, 5), (2, "b", 8, 8)]
        db.execute("INSERT INTO items VALUES(1,'a',?,?)", (weight, credit))
        assert db.execute(sql).fetchall() == []


def test_sparse_credit_requires_a_declared_column() -> None:
    with pytest.raises(ValueError):
        statement("items", "region", "item", "qty", 1, "paid", sparse_credit=True)


def test_nullable_group_keys_and_last_part_ties_have_independent_orders(tmp_path):
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute(
            "create table items (k text, month text, item text, weight integer, free integer)"
        )
        top = (2**63 - 1) // 2
        db.executemany(
            "INSERT INTO items VALUES(?,?,?,?,?)",
            [
                (None, "A", None, top, 1),
                (None, "A", "", top, 1),
                ("", "A", "v", 1, 1),
                ("", "A", None, 2, 1),
            ],
        )
        args = ("split", "items", "k,month", "item", "weight", "free", "paid")
        a = invoke(tmp_path, *args)
        b = invoke(tmp_path, *args, "--nulls-last")
        assert b.returncode == a.returncode == 0
        assert db.execute(a.stdout.decode()).fetchone() == (None, "A", None, top, top)
        assert db.execute(b.stdout.decode()).fetchall() == [
            (None, "A", "", top, top),
            (None, "A", None, top, top - 1),
            ("", "A", "v", 1, 1),
            ("", "A", None, 2, 1),
        ]


def test_allocate_overflow_ties_and_empty_groups(tmp_path):
    result = invoke(tmp_path, "split", "units", "tenant", "label", "amount", "1", "charged")
    assert result.returncode == 0, result.stderr
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("create table units (tenant text,label text,amount integer)")
        db.executemany(
            "insert into units values(?,?,?)",
            [
                ("big", "A", 10_000_000_000),
                ("big", "B", 20_000_000_000),
                ("single", "Z", 9_223_372_036_854_775_807),
                ("nil", None, 0),
                ("nil", "", 0),
                ("tie", "x", 4_000_000_000),
                ("tie", None, 4_000_000_000),
            ],
        )
        sql = result.stdout.decode("utf-8")
        rows = db.execute(sql, (7_000_000_000,)).fetchall()
        assert rows == [
            ("big", "A", 10_000_000_000, 7_666_666_667),
            ("big", "B", 20_000_000_000, 15_333_333_333),
            ("nil", None, 0, 0),
            ("nil", "", 0, 0),
            ("single", "Z", 9_223_372_036_854_775_807, 9_223_372_029_854_775_807),
            ("tie", None, 4_000_000_000, 500_000_000),
            ("tie", "x", 4_000_000_000, 500_000_000),
        ]
        assert db.execute(sql, (7_000_000_001,)).fetchall()[-1][-1] == 499_999_999
        assert all(a == b for _, _, a, b in db.execute(sql, (0,)))


def test_apportion_rejects_statement_fragments(tmp_path):
    result = invoke(
        tmp_path, "split", "units; drop table units", "tenant", "label", "amount", "1", "charged"
    )
    assert result.returncode != 0 and not result.stdout


def test_integer_settlement_preserves_exact_entitlements_over_many_scales():
    rng = Random(5109)
    query = statement("slices", "batch", "part", "amount", 1, "paid")
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE slices(batch INTEGER, part INTEGER, amount INTEGER)")
        for iteration in range(120):
            size = rng.randint(2, 10)
            limit = rng.choice([0, 10, 10**6, 10**10, (2**63 - 1) // size])
            values = [rng.randint(0, limit) for _ in range(size)]
            total = sum(values)
            free = rng.randint(0, total + 1)
            balance = max(0, total - free)
            ideals = [Fraction(balance * n, total or 1) for n in values]
            left = balance - sum(map(int, ideals))
            best = sorted(range(size), key=lambda k: ideals[k] % 1, reverse=True)[:left]
            db.execute("DELETE FROM slices")
            db.executemany(
                "INSERT INTO slices VALUES(?,?,?)",
                [(iteration, i, w) for i, w in enumerate(values)],
            )
            assert db.execute(query, (free,)).fetchall() == [
                (iteration, i, w, int(ideals[i]) + (i in best)) for i, w in enumerate(values)
            ]
