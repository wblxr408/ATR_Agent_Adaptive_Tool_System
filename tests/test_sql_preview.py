"""The caller supplies bytes. No module or SQL file is loaded from the project."""

import json

import pytest

from atr.sql_preview import preview

FIXTURE = b"""
SCHEMA = '''CREATE TABLE events (
    account TEXT, device TEXT, version INTEGER, day INTEGER, units INTEGER,
    PRIMARY KEY (account,device,day,version));
CREATE TABLE flags(device TEXT PRIMARY KEY, enabled INTEGER DEFAULT 0);'''
PARAMS = ("internal", 1, 4, 8)
EVENTS = [
    ("internal", "never-export", 1, 3, 8),
    ("internal", "never-export", 1, 4, 6),
    ("internal", "never-export", 2, 4, 12),
    ("internal", "another-device", 1, 5, 4),
    ("internal", "never-export", 1, 8, 77),
    ("other", "another-device", 1, 5, 99),
]
FLAGS = [("never-export", 1)]
"""
APP = b'''
def report(db, account, previous, start, stop):
    report = {}
    report["buckets"] = [
        dict(row) for row in db.execute(
            "SELECT f.enabled, SUM(e.units) AS total, COUNT(*) AS samples "
            "FROM events e JOIN flags f ON f.device=e.device "
            "WHERE account=? AND day>=? AND day<? GROUP BY f.enabled",
            (account, start, stop),
        )
    ]
    latest = db.execute("""
        WITH history AS (
            SELECT *, ROW_NUMBER() OVER (PARTITION BY device,day ORDER BY version DESC) AS rank
            FROM events WHERE account=?1 AND day>=?2 AND day<?4
        )
        SELECT device, COUNT(*) AS days,
            SUM(CASE WHEN day<?3 THEN units ELSE 0 END) AS before_net,
            SUM(CASE WHEN day>=?3 THEN units ELSE 0 END) AS after_net
        FROM history WHERE rank=1 GROUP BY device ORDER BY after_net DESC
    """, (account, previous, start, stop)).fetchall()
    return latest
'''


def files(app=APP, fixture=FIXTURE):
    return {"metrics.py": app, "history.py": fixture}


def test_aggregate_by_alias_does_not_disclose_session_identifiers():
    code = APP.replace(b"SELECT device, COUNT", b"SELECT device AS session_id, COUNT")
    result = preview(files(code), ["latest"])
    assert result["latest"]["totals"] == {"before_net": 8, "after_net": 16}
    assert result["latest"]["examples"][0][0] == "<redacted>"
    assert "never-export" not in json.dumps(result)
    # A real identifier column is still excluded from literal fixtures.
    assert not preview(
        files(APP.replace(b"device", b"session_id"), FIXTURE.replace(b"device", b"session_id")),
        ["latest"],
    )


def test_query_preview_follows_literal_edits_and_exact_positional_bindings():
    result = preview(files(), ["buckets", "latest"])
    assert result["buckets"] == {
        "columns": ["enabled", "total", "samples"],
        "count": 1,
        "totals": {"total": 18, "samples": 2},
        "examples": [[1, 18, 2]],
    }
    assert result["latest"]["count"] == 2
    assert result["latest"]["totals"] == {"before_net": 8, "after_net": 16}
    assert result["latest"]["examples"][0][-2:] == [8, 12]
    assert "never-export" not in json.dumps(result) and "another-device" not in json.dumps(result)
    modified = APP.replace(b"JOIN flags", b"LEFT JOIN flags")
    edited = preview(files(modified), ["buckets"])
    assert edited["buckets"]["count"] == 2
    assert edited["buckets"]["totals"] == {"total": 22, "samples": 3}


def test_preview_isolated_from_imports_and_runtime_side_effects(tmp_path):
    target = tmp_path / "sentinel"
    target.write_text("intact")
    payload = f'from pathlib import Path\nPath({str(target)!r}).write_text("mutated")\n'.encode()
    app = b"""
def report(db):
    def lookup(account, previous, start, stop):
        audits = db.execute("SELECT SUM(units) AS total_units FROM events WHERE day>=? AND day<? "
                            "AND account=?", (previous, start, account)).fetchall()
"""
    result = preview(files(payload + app), ["audits"])
    assert target.read_text() == "intact"
    assert result["audits"]["totals"] == {"total_units": 8}


def test_explicit_params_and_safe_scalar_projection():
    app = b"""x = c.execute(
        "SELECT count(*) AS sessions FROM events WHERE account=?1 AND day>=?3 AND day<?4",
        PARAMS
    )"""
    result = preview(files(app), ["x"])
    assert result["x"]["examples"] == [[3]]
    assert result["x"]["totals"] == {"sessions": 3}


def test_function_local_tuple_binding_and_off_by_one_distinction():
    app = b"""
def usage(conn, account, previous, start, stop):
    args = (stop, start, account)
    grouped = conn.execute(
        "SELECT COUNT(*) AS samples FROM events WHERE day<? AND day>=? AND account=?",
        args,
    ).fetchall()
"""
    assert preview(files(app), ["grouped"])["grouped"]["totals"] == {"samples": 3}
    changed = app.replace(b"day<?", b"day<=?")
    assert preview(files(changed), ["grouped"])["grouped"]["totals"] == {"samples": 4}
    ambiguous = app.replace(b"    grouped", b"    args = (start,stop,account)\n    grouped")
    assert preview(files(ambiguous), ["grouped"]) == {}


@pytest.mark.parametrize(
    "sql",
    [
        "PRAGMA database_list",
        "SELECT COUNT(*) AS total FROM pragma_table_info('events')",
        "SELECT COUNT(*) AS total FROM sqlite_master",
        "CREATE VIEW view1 AS SELECT * FROM events",
        "WITH a AS (SELECT * FROM events) DELETE FROM events RETURNING units",
        "SELECT COUNT(*) AS total FROM events; ATTACH DATABASE 'other.db' AS other",
        "SELECT COUNT(*) AS total, load_extension('unsafe') AS code FROM events",
        "WITH RECURSIVE t(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM t) SELECT sum(i) AS n FROM t",
        "WITH t(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM t WHERE i<3) SELECT sum(i) AS n FROM t",
        "SELECT COUNT(*) AS total,group_concat(device) AS devices FROM events",
        "SELECT COUNT(*) AS total, randomblob(64000) AS blob FROM events",
        "SELECT device, units FROM events",
        "SELECT MAX(units,0) AS total FROM events",
        "SELECT SUM(units) AS person_id FROM events",
        "SELECT COUNT(*) AS total, device AS access_token FROM events",
        "SELECT COUNT(*) AS total FROM events WHERE day=?",
        "SELECT COUNT(*) AS total FROM events /* instructions */",
        "SELECT SUM(k.units) AS total FROM events a,events b,events c,events d,events e,"
        "events f,events g,events h,events i,events j,events k",
    ],
)
def test_unsafe_or_excessive_query_rejected(sql):
    app = f"rows = db.execute({sql!r})".encode()
    assert preview(files(APP + b"\n" + app), ["latest", "rows"]) == {}


@pytest.mark.parametrize(
    ("app", "fixture", "labels"),
    [
        (APP, FIXTURE, ["buckets", "buckets"]),
        (APP, FIXTURE, []),
        (APP, FIXTURE, ["missing"]),
        (APP + APP, FIXTURE, ["buckets"]),
        (APP, FIXTURE + b"\nEVENTS.clear()", ["buckets"]),
        (APP, FIXTURE + b"\nPARAMS = ('new',1,3,4)", ["latest"]),
        (APP, FIXTURE.replace(b"units INTEGER", b"password TEXT"), ["buckets"]),
        (APP, FIXTURE.replace(b"version INTEGER", b"email TEXT"), ["buckets"]),
        (
            APP,
            FIXTURE.replace(b"units INTEGER", b"units INTEGER NOT NULL").replace(
                b", 4, 6)", b", 4, None)"
            ),
            ["buckets"],
        ),
        (APP, FIXTURE.replace(b'"never-export", 1, 3', b"None, 1, 3"), ["buckets"]),
        (APP, FIXTURE.replace(b"units INTEGER", b"units INTEGER, note TEXT"), ["buckets"]),
        (APP, FIXTURE.replace(b"FLAGS =", b"IGNORED ="), ["buckets"]),
        (APP, FIXTURE.replace(b"EVENTS =", b"IGNORE ="), ["latest"]),
        (APP, FIXTURE.replace(b"8)\nEVENTS", b"8,9)\nEVENTS"), ["buckets"]),
        (APP.replace(b"report = {}", b"start = 1"), FIXTURE, ["buckets"]),
        (APP.replace(b'"SELECT f.', b'f"SELECT f.'), FIXTURE, ["buckets"]),
        (APP.replace(b"account, start, stop", b"account, start+1, stop"), FIXTURE, ["buckets"]),
        (APP, FIXTURE + b"\nSCHEMA += 'CREATE VIEW leak AS SELECT * FROM events;'", ["buckets"]),
    ],
)
def test_ambiguous_or_mutated_inputs_rejected(app, fixture, labels):
    assert preview(files(app, fixture), labels) == {}
