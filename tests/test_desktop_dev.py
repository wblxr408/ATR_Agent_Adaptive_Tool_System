"""Use the actual report and SQLite as the downstream consumers of operator edits."""

import ast
import json
import sqlite3

import pytest

from scripts.desktop_dev import task


def _fixture(tmp_path):
    job = task()
    for n, b in job["files"].items():
        (tmp_path / n).write_bytes(b)
    return job


def _audit(tmp_path):
    job = _fixture(tmp_path)
    assert not all(job["verify"](tmp_path, 1).values())
    data = {}
    for node in ast.parse((tmp_path / "ledger.py").read_text(encoding="utf8")).body:
        if isinstance(node, ast.Assign):
            data[node.targets[0].id] = ast.literal_eval(node.value)
    db = sqlite3.connect(":memory:")
    try:
        db.executescript(data["SCHEMA"])
        db.executemany("INSERT INTO samples VALUES (?,?,?,?,?,?,?,?,?,?,?)", data["SAMPLES"])
        db.executemany("INSERT INTO cursors VALUES (?,?,?,?)", data["CURSORS"])
        rows = db.execute(
            "select source,sum(input_tokens+output_tokens),count(*) from samples where client=? and timestamp>=? and timestamp<? group by source",
            data["PARAMS"],
        ).fetchall()
        missing = sorted(
            s
            for s, _, _ in rows
            if db.execute("select atr_seen from cursors where source=?", (s,)).fetchone() is None
        )
        report = dict(
            samples=sum(n for _, _, n in rows),
            sessions=len(rows),
            total_tokens=sum(v for _, v, _ in rows),
            lost_sources=missing,
            lost_tokens=sum(v for s, v, _ in rows if s in missing),
        )
    finally:
        db.close()
    assert len(missing) > 2 and report["samples"] == 60 and report["samples"] > report["sessions"]
    path = tmp_path / "audit.json"
    path.write_text(json.dumps(report), encoding="utf8")
    return job, report


def test_public_diagnostic_requires_the_actual_omitted_sources(tmp_path):
    job, report = _audit(tmp_path)
    path = tmp_path / "audit.json"
    checks = job["verify"](tmp_path, 1)
    assert checks and all(checks.values()), checks
    report["lost_sources"].pop()
    path.write_text(json.dumps(report), encoding="utf8")
    assert not all(job["verify"](tmp_path, 1).values())


def _query(model=False, full=True):
    key = "s.model" if model else "case when c.atr_seen in (0,1) then c.atr_seen else -1 end"
    query = f"""
    with by_session AS (
        select {key} as label, s.source, count(*) as n,
        sum(s.input_tokens+s.output_tokens) gross,
        sum(max(s.input_tokens-s.cached_input_tokens,0)+s.output_tokens) net
        from samples s left join cursors c on s.source=c.source
        where s.client=? and s.timestamp>=? and s.timestamp<?
        group by label,s.source
    ), ranked as (
        select *, row_number() over(partition by label order by net) as pos,
        count(*) over(partition by label) as size from by_session
    )
    select """
    if model:
        query += "label as model, sum(gross) as total_tokens, count(*) as sessions,"
    else:
        query += "label as atr_seen, count(*) as sessions, sum(gross) as total_tokens,"
    query += "sum(n) samples,sum(net) net_tokens"
    if full:
        query += ",max(case when pos=(size*95+99)/100 then net end) as p95_net"
    return (
        query
        + " from ranked group by label order by "
        + ("net_tokens desc,label" if model else "label")
    )


def _apply(tmp_path, cohort, model=None):
    path = tmp_path / "usage_probe.py"
    source = ast.parse(path.read_text(encoding="utf8"))
    for node in ast.walk(source):
        if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
            continue
        if node.value.startswith("SELECT c.atr_seen"):
            node.value = cohort
        elif model and node.value.startswith("SELECT model,"):
            node.value = model
    path.write_text(ast.unparse(source), encoding="utf8")


@pytest.mark.parametrize("turn", [2, 3])
def test_sql_grade_executes_the_actual_queries(tmp_path, turn):
    job, _ = _audit(tmp_path)
    assert not all(job["verify"](tmp_path, turn).values())
    _apply(tmp_path, _query(full=turn == 3), _query(model=True) if turn == 3 else None)
    checks = job["verify"](tmp_path, turn)
    assert all(checks.values()), checks


@pytest.mark.parametrize(
    "old,new",
    [
        ("left join", "join"),
        ("c.atr_seen in (0,1)", "c.atr_seen is not null"),
        ("s.timestamp>=?", "s.timestamp>?"),
        ("s.timestamp<?", "s.timestamp<=?"),
        ("max(s.input_tokens-s.cached_input_tokens,0)", "s.input_tokens-s.cached_input_tokens"),
        ("+s.output_tokens) net", "+s.output_tokens+s.reasoning_output_tokens) net"),
        ("size*95+99", "size*95+100"),
        ("label,s.source", "label,s.source,s.item"),
        ("net_tokens desc,label", "net_tokens desc,label desc"),
    ],
)
def test_public_or_hidden_behavior_rejects_wrong_results(tmp_path, old, new):
    job, _ = _audit(tmp_path)
    _apply(tmp_path, _query().replace(old, new), _query(model=True).replace(old, new))
    checks = job["verify"](tmp_path, 3)
    assert checks["scope"] and not all(checks.values()), checks


def test_scoring_never_runs_python_or_allows_sql_writes(tmp_path):
    job, _ = _audit(tmp_path)
    _apply(tmp_path, "DELETE FROM samples RETURNING 1", _query(model=True))
    checks = job["verify"](tmp_path, 3)
    assert not all(checks.values())
    path = tmp_path / "usage_probe.py"
    path.write_text("raise AssertionError()\n" + path.read_text(encoding="utf8"), encoding="utf8")
    assert not job["verify"](tmp_path, 3)["scope"]
