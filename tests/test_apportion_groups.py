"""Exercise SQLite allocations with variable entitlements and nullable group keys."""

import sqlite3
from contextlib import closing

import pytest

from atr.apportion import statement


def test_variable_credit_is_independent_for_each_nullable_tuple():
    sql = statement("usage", "site, channel", "slot", "volume", "credit", "due")
    limit = 2**63 - 1
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE usage(site, channel, slot, volume, credit)")
        db.executemany(
            "INSERT INTO usage VALUES(?,?,?,?,?)",
            [
                ("x", "", 2, 4, 1),
                ("x", "", 1, 4, 1),
                ("x", None, 1, 4, 5),
                (None, "x", 1, 3, 1),
                (None, None, 1, 0, 0),
                ("x", "q", 2, limit // 2, 1),
                ("x", "q", 1, limit // 2 + 1, 1),
                ("x", "r", 1, limit, limit),
            ],
        )
        cursor = db.execute(sql)
        assert [c[0] for c in cursor.description] == ["site", "channel", "slot", "volume", "due"]
        assert cursor.fetchall() == [
            (None, None, 1, 0, 0),
            (None, "x", 1, 3, 2),
            ("x", None, 1, 4, 0),
            ("x", "", 1, 4, 4),
            ("x", "", 2, 4, 3),
            ("x", "q", 1, limit // 2 + 1, limit // 2),
            ("x", "q", 2, limit // 2, limit // 2),
            ("x", "r", 1, limit, 0),
        ]


def test_compound_keys_are_not_serialized_and_keep_parameter_number():
    query = statement("ledger", "k,g,x", "row", "n", 2, "b")
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE ledger(k,g,x,row,n)")
        db.executemany(
            "INSERT INTO ledger VALUES(?,?,?,?,?)",
            [
                ("m", "ab", "c", 2, 10),
                ("m", "a", "bc", 1, 10),
                ("m", "a", None, 2, 9),
                ("a", "z", "z", 3, 8),
            ],
        )
        assert db.execute(query, (123, 2)).fetchall() == [
            ("a", "z", "z", 3, 8, 6),
            ("m", "a", None, 2, 9, 7),
            ("m", "a", "bc", 1, 10, 8),
            ("m", "ab", "c", 2, 10, 8),
        ]


def test_single_group_credit_inside_existing_query_and_missing_credit_column():
    with closing(sqlite3.connect(":memory:")) as db:
        query = statement("basis", "key", "row", "value", "offset", "final")
        source = "WITH basis(key,row,value,offset) AS (VALUES(1,'a',6,1),(1,'b',2,1)) "
        assert db.execute(source + "SELECT * FROM (" + query + ")").fetchall() == [
            (1, "a", 6, 5),
            (1, "b", 2, 2),
        ]
        with pytest.raises(sqlite3.OperationalError):
            db.execute(source.replace("offset", "missing") + "SELECT * FROM (" + query + ")")


@pytest.mark.parametrize("invalid", [None, 1.5, -1, 2, "1"])
def test_malformed_or_inconsistent_group_credit_does_not_publish_partial_billing(invalid):
    query = statement("basis", "category", "item", "value", "credit", "due")
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE basis(category,item,value,credit)")
        db.executemany(
            "INSERT INTO basis VALUES(?,?,?,?)",
            [(1, 1, 50, 1), (1, 2, 50, invalid), (2, 1, 80, 4)],
        )
        assert db.execute(query).fetchall() == []


@pytest.mark.parametrize("slot,weight", [(1, 4), (2, None), (2, -1), (2, 1.25)])
def test_invalid_weights_or_repeated_parts_cannot_hide_in_nullable_group(slot, weight):
    sql = statement("items", "zone,segment", "slot", "weight", 1, "share")
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE items(zone,segment,slot,weight)")
        db.executemany(
            "INSERT INTO items VALUES(?,?,?,?)",
            [(1, None, 1, 2), (1, None, slot, weight)],
        )
        assert db.execute(sql, (1,)).fetchall() == []


@pytest.mark.parametrize(
    ("groups", "credit"),
    [
        ("a,a", "limit"),
        ("a,A", 1),
        ("a,,b", 1),
        ("a,PART", "limit"),
        ("a,atr_order", 1),
        ("a,b --", 1),
        ("a,b", "amount"),
        ("a,b", "B"),
        ("a,b", "x) FROM other"),
        ("a,b", "other.x"),
        ("a,b", "atr_input"),
        ("a,b", 33),
        ("a,b", 0),
        ("a,b", True),
        ("a", True),
    ],
)
def test_invalid_column_and_binding_contracts_are_rejected(groups, credit):
    with pytest.raises(ValueError):
        statement("basis", groups, "part", "amount", credit, "due")
