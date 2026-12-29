"""The generated statement is consumed by SQLite, with arbitrary identifiers."""

import sqlite3
from contextlib import closing
from fractions import Fraction
from random import Random

from test_workbench import invoke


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
    from atr.apportion import statement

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
