"""Fifty fixed consumer outcomes for local data execution, not model-cost evidence."""

from __future__ import annotations

import json

import pytest

from atr.local_workflows import LocalWorkflows

SALES = """id,team,score,note
001,北,10,"a,b"
002,北,2,""
003,南,0,设备
004,南,-2,设备
"""
MORE = """id,team,score,note
001,北,10,"a,b"
002,北,5,""
003,南,0,设备
005,东,3,设备
"""


def _make(tmp_path, sales=SALES, other=MORE, **kw):
    ws = tmp_path / "data"
    ws.mkdir()
    (ws / "samples.csv").write_text(sales, encoding="utf-8", newline="")
    (ws / "more.csv").write_text(other, encoding="utf-8", newline="")
    engine = LocalWorkflows(
        tmp_path / "home",
        ws,
        task_id="analysis",
        read_paths=["samples.csv", "more.csv"],
        write_paths=["subset.json", "subset.csv", "plot.svg"],
        **kw,
    )
    return engine, engine.bind("samples.csv")["input_ref"], engine.bind("more.csv")["input_ref"]


@pytest.mark.parametrize(
    ("metric", "expected"),
    [
        ("sum:score", "10"),
        ("count", "4"),
        ("avg:score", "2.5"),
        ("min:score", "-2"),
        ("max:score", "10"),
        ("sum:id", "10"),
        ("avg:id", "2.5"),
    ],
)
def test_global_statistics(tmp_path, metric, expected):
    engine, ref, _ = _make(tmp_path)
    result = engine.execute(
        {"input": ref, "steps": [{"op": "aggregate", "metrics": [metric]}]}, "profile"
    )
    assert result["rows"] == [{metric: expected}]


@pytest.mark.parametrize(
    ("values", "metric", "expected"),
    [
        ("0.1\n0.2\n-0.3", "sum:v", "0"),
        ("1\n2\n3", "variance:v", "1"),
        ("1\n2\n3", "stddev:v", "1"),
        ("-1.5\n+1.5", "avg:v", "0"),
        ("1e-12\n2e-12", "sum:v", "0.000000000003"),
        ("99999999999999999999.99\n1.01", "sum:v", "100000000000000000001"),
        ("12", "stddev:v", ""),
        ("", "sum:v", "0"),
        ("", "avg:v", ""),
    ],
)
def test_scientific_measures(tmp_path, values, metric, expected):
    engine, ref, _ = _make(tmp_path, sales="v\n" + values)
    result = engine.execute(
        {"input": ref, "steps": [{"op": "aggregate", "metrics": [metric]}]}, "statistics"
    )
    assert result["rows"] == [{metric: expected}]


@pytest.mark.parametrize(
    ("operation", "ids"),
    [
        ({"op": "filter", "field": "score", "cmp": "gt", "value": 2}, ["001"]),
        ({"op": "filter", "field": "score", "cmp": "gte", "value": 2}, ["001", "002"]),
        ({"op": "filter", "field": "id", "cmp": "eq", "value": "2"}, []),
        ({"op": "filter", "field": "id", "cmp": "eq", "value": "002"}, ["002"]),
        ({"op": "filter", "field": "score", "cmp": "lt", "value": 0}, ["004"]),
        ({"op": "filter", "field": "score", "cmp": "lte", "value": 0}, ["003", "004"]),
        ({"op": "filter", "field": "note", "cmp": "contains", "value": "备"}, ["003", "004"]),
        ({"op": "filter", "field": "team", "cmp": "ne", "value": "南"}, ["001", "002"]),
        ({"op": "unique", "fields": ["team"]}, ["001", "003"]),
        ({"op": "unique", "fields": ["note"]}, ["001", "002", "003"]),
        ({"op": "top_k", "field": "score", "k": 2}, ["001", "002"]),
        ({"op": "top_k", "field": "score", "k": 2, "desc": False}, ["004", "003"]),
        ({"op": "drop_invalid", "fields": ["note"]}, ["001", "003", "004"]),
    ],
    ids=[
        "gt",
        "gte",
        "preserve-id",
        "exact-id",
        "negative",
        "nonpositive",
        "unicode",
        "exclude",
        "first-team",
        "unique-note",
        "largest",
        "smallest",
        "missing-note",
    ],
)
def test_ordered_selection(tmp_path, operation, ids):
    engine, ref, _ = _make(tmp_path)
    steps = [operation, {"op": "select", "fields": ["id"]}]
    outcome = engine.execute({"input": ref, "steps": steps}, "subset")
    assert [row["id"] for row in outcome["rows"]] == ids


@pytest.mark.parametrize(
    ("row", "field", "answer"),
    [
        (0, "id", "001"),
        (0, "note", "a,b"),
        (1, "note", ""),
        (2, "note", "设备"),
        (3, "score", "-2"),
    ],
)
def test_cell_exact(tmp_path, row, field, answer):
    engine, ref, _ = _make(tmp_path)
    result = engine.execute(
        {
            "input": ref,
            "steps": [
                {"op": "cell", "row": row, "column": field},
            ],
        },
        "look",
    )
    assert result["value"] == answer


@pytest.mark.parametrize(
    ("step", "error"),
    [
        ({"op": "aggregate", "metrics": ["sum:note"]}, "invalid_number"),
        ({"op": "aggregate", "metrics": ["avg:score", "avg:score"]}, "invalid_fields"),
        ({"op": "cell", "row": 4, "column": "team"}, "row_out_of_range"),
        ({"op": "cell", "row": -1, "column": "team"}, "invalid_plan"),
        ({"op": "select", "fields": ["id", "id"]}, "invalid_fields"),
        ({"op": "filter", "cmp": "contains", "field": "absent", "value": ""}, "invalid_fields"),
        ({"op": "top_k", "k": 0, "field": "score"}, "invalid_plan"),
        ({"op": "count", "sql": "select 1"}, "invalid_plan"),
    ],
    ids=[
        "bad-sum",
        "alias-collision",
        "missing-row",
        "negative-index",
        "duplicate-fields",
        "absent-filter",
        "empty-rank",
        "unknown-argument",
    ],
)
def test_reject_invalid_analysis(tmp_path, step, error):
    engine, ref, _ = _make(tmp_path)
    result = engine.execute({"input": ref, "steps": [step]}, "invalid")
    assert result == {"status": "failed", "error": error}


def test_large_external_group(tmp_path):
    engine, ref, _ = _make(tmp_path, "group,score\n" + "A,0.01\nB,0.20\n" * 25000)
    result = engine.execute(
        {
            "input": ref,
            "steps": [
                {"op": "aggregate", "group_by": ["group"], "metrics": ["sum:score"]},
            ],
        },
        "rollup",
    )
    assert result["rows"] == [
        {"group": "A", "sum:score": "250"},
        {"group": "B", "sum:score": "5000"},
    ]


def test_multi_file_union(tmp_path):
    engine, ref, other = _make(tmp_path)
    result = engine.execute(
        {
            "input": ref,
            "steps": [
                {"op": "union", "right": other},
                {"op": "aggregate", "metrics": ["sum:score", "count"]},
            ],
        },
        "all",
    )
    assert result["rows"] == [{"count": "8", "sum:score": "28"}]


def test_multi_file_branching(tmp_path):
    engine, ref, other = _make(tmp_path)
    result = engine.execute(
        {
            "input": ref,
            "steps": [
                {"id": "before", "op": "aggregate", "group_by": ["team"], "metrics": ["sum:score"]},
                {
                    "id": "after",
                    "op": "aggregate",
                    "from": other,
                    "group_by": ["team"],
                    "metrics": ["sum:score"],
                },
                {"op": "diff", "from": "before", "right": "after", "key": "team"},
            ],
        },
        "quarter",
    )
    assert result["rows"] == [
        {"key": "北", "change": "changed", "column": "sum:score", "left": "12", "right": "15"},
        {"key": "南", "change": "changed", "column": "sum:score", "left": "-2", "right": "0"},
        {"key": "东", "change": "only_right", "column": "", "left": "", "right": ""},
    ]


def test_outer_join_keeps_unmatched(tmp_path):
    engine, ref, other = _make(tmp_path)
    result = engine.execute(
        {
            "input": ref,
            "steps": [
                {"op": "join", "right": other, "key": "id", "how": "left"},
            ],
        },
        "left",
    )
    assert result["rows"][3]["id"] == "004" and result["rows"][3]["right.team"] == ""


def test_duplicate_identifier_rejects_join(tmp_path):
    engine, ref, other = _make(tmp_path, other="id,team\n001,A\n001,B\n")
    result = engine.execute(
        {
            "input": ref,
            "steps": [
                {"op": "join", "right": other, "key": "id"},
            ],
        },
        "join",
    )
    assert result["error"] == "duplicate_key"


def test_multiline_quoted_export(tmp_path):
    engine, ref, _ = _make(tmp_path, 'note\n"line one\nline two"\n')
    plan = {"input": ref, "steps": [{"op": "export", "format": "json", "path": "subset.json"}]}
    assert engine.execute(plan, "multiline")["status"] == "succeeded"
    assert json.loads((tmp_path / "data" / "subset.json").read_text()) == [
        {"note": "line one\nline two"},
    ]


def test_refuses_nonfinite_statistics(tmp_path):
    engine, ref, _ = _make(tmp_path, "v\nInfinity\n")
    result = engine.execute(
        {"input": ref, "steps": [{"op": "aggregate", "metrics": ["max:v"]}]}, "invalid"
    )
    assert result["error"] == "invalid_number"


def test_late_malformed_row_does_not_publish(tmp_path):
    engine, ref, _ = _make(tmp_path, "id,n\n" + "01,1\n" * 9000 + "02\n")
    result = engine.execute(
        {
            "input": ref,
            "steps": [
                {"op": "export", "path": "subset.json", "format": "json"},
            ],
        },
        "bad",
    )
    assert result["error"] == "invalid_row"
    (tmp_path / "data" / "samples.csv").write_text("id,n\n03,9\n")
    fresh = engine.bind("samples.csv")["input_ref"]
    result = engine.execute(
        {
            "input": fresh,
            "steps": [
                {"op": "export", "path": "subset.json", "format": "json"},
            ],
        },
        "good",
    )
    assert result["status"] == "succeeded"
    assert json.loads((tmp_path / "data" / "subset.json").read_text()) == [{"id": "03", "n": "9"}]
