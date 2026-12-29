"""Exercise repairs as consumed by the two SQLite report widgets."""

import ast
import sqlite3
from contextlib import closing

import pytest

from scripts.desktop_repair import task


def _prepare(root):
    job = task()
    for name, body in job["files"].items():
        (root / name).write_bytes(body)
    return job["verify"]


def _submit(root, models, movements=None):
    path = root / "billing.py"
    tree = ast.parse(path.read_bytes())
    for value in ast.walk(tree):
        if isinstance(value, ast.Assign) and isinstance(value.targets[0], ast.Name):
            sql = {"models": models, "movements": movements}.get(value.targets[0].id)
            if sql is not None:
                call = next(
                    c
                    for c in ast.walk(value.value)
                    if isinstance(c, ast.Call)
                    and isinstance(c.func, ast.Attribute)
                    and c.func.attr == "execute"
                )
                call.args[0] = ast.Constant(sql)
    path.write_text(ast.unparse(tree), encoding="utf8")


def test_initial_shipping_report_really_overcounts_revisions(tmp_path):
    verify = _prepare(tmp_path)
    records = {
        n.targets[0].id: ast.literal_eval(n.value)
        for n in ast.parse((tmp_path / "records.py").read_bytes()).body
        if isinstance(n, ast.Assign)
    }
    client, _, start, end = records["PARAMS"]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(records["SCHEMA"])
        db.executemany("INSERT INTO samples VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", records["SAMPLES"])
        raw, distinct = db.execute(
            "SELECT count(*),count(distinct source||':'||item) FROM samples WHERE client=? "
            "AND timestamp>=? AND timestamp<?",
            (client, start, end),
        ).fetchone()
    assert raw > distinct > 10
    for turn in (1, 2):
        checks = verify(tmp_path, turn)
        assert checks.get("scope") and checks.get("models_public") is False, checks
        if turn == 2:
            assert not checks["movements_public"], checks


def _summary(snapshot, group):
    start = "?2" if snapshot == "?3" else "?3"
    return f"""
    SELECT {group},sum(input_tokens+output_tokens) AS total_tokens,
           count(*) AS samples,count(distinct source) AS sessions,
           sum(max(0,input_tokens-cached_input_tokens)+output_tokens) AS net_tokens
    FROM (
        SELECT *,row_number() over(
              partition by source,item order by received desc,revision desc
        ) AS r FROM samples WHERE client=?1 AND known=1 AND received<{snapshot}
    )
    WHERE r=1 AND timestamp>={start} AND timestamp<{snapshot}
    GROUP BY {group}
    """


MODELS = _summary("?3", "model") + " ORDER BY net_tokens DESC,model ASC"
MOVEMENTS = f"""
WITH prev AS ({_summary("?3", "source,model")}),
     curr AS ({_summary("?4", "source,model")})
SELECT coalesce(p.source,c.source) source, coalesce(p.model,c.model) model,
       coalesce(p.net_tokens,0) before_net,coalesce(c.net_tokens,0) after_net,
       coalesce(c.net_tokens,0)-coalesce(p.net_tokens,0) delta,
       CASE WHEN p.source IS NULL THEN 'new' WHEN c.source IS NULL THEN 'gone'
            ELSE 'kept' END status
FROM prev p FULL OUTER JOIN curr c ON p.source=c.source AND p.model IS c.model
ORDER BY source,model
"""


@pytest.mark.parametrize("turn", [1, 2])
def test_accurate_settlement_passes_each_turn(tmp_path, turn):
    verify = _prepare(tmp_path)
    _submit(tmp_path, MODELS, MOVEMENTS if turn == 2 else None)
    checks = verify(tmp_path, turn)
    assert checks.get("models_public") and all(checks.values()), checks


@pytest.mark.parametrize(
    "query,old,new,case",
    [
        ("models", "received<?3", "received<=?3", "boundary"),
        ("models", "received desc,revision desc", "revision desc,received desc", "revision"),
        ("models", "revision desc", "revision asc", "revision"),
        ("models", "known=1", "1=1", "unknown"),
        ("models", "received<?3", "received<?3 AND timestamp>=?2", "reassigned"),
        ("models", "timestamp>=?2", "timestamp>?2", "boundary"),
        ("models", "timestamp<?3", "timestamp<=?3", "boundary"),
        ("models", "client=?1", "?1 IS NOT NULL", "client"),
        ("models", "distinct source", "source", "multiplicity"),
        (
            "models",
            "max(0,input_tokens-cached_input_tokens)",
            "input_tokens-cached_input_tokens",
            "clamp",
        ),
        ("models", "net_tokens DESC,model ASC", "net_tokens DESC,model DESC", "ties"),
        ("movements", "received<?3", "received<?4", "asof"),
        ("movements", "p.model IS c.model", "p.model=c.model", "null_model"),
        ("movements", "FULL OUTER JOIN", "JOIN", "one_sided"),
        ("movements", "p.source IS NULL", "coalesce(p.net_tokens,0)=0", "zero"),
        ("movements", "p.source=c.source AND", "", "multiplicity"),
        ("movements", "source,model", "source,model,item", "multiplicity"),
        (
            "movements",
            "p.model IS c.model",
            "coalesce(p.model,'')=coalesce(c.model,'')",
            "null_model",
        ),
    ],
)
def test_functional_mistakes_are_detected_in_independent_histories(tmp_path, query, old, new, case):
    verify = _prepare(tmp_path)
    models = MODELS.replace(old, new) if query == "models" else MODELS
    movements = MOVEMENTS.replace(old, new) if query == "movements" else MOVEMENTS
    _submit(tmp_path, models, movements)
    checks = verify(tmp_path, 2)
    assert checks.get("scope") and checks.get(query + "_" + case) is False, checks
    other = "movements" if query == "models" else "models"
    assert all(v for k, v in checks.items() if k.startswith(other + "_")), checks


def test_no_execution_of_submission_or_write_queries(tmp_path):
    verify = _prepare(tmp_path)
    _submit(tmp_path, "DELETE FROM samples RETURNING *", MOVEMENTS)
    checks = verify(tmp_path, 2)
    assert checks.get("models_public") is False and checks.get("movements_public"), checks
    path = tmp_path / "billing.py"
    path.write_text("raise RuntimeError()\n" + path.read_text(encoding="utf8"), encoding="utf8")
    assert verify(tmp_path, 2).get("scope") is False
    _submit(tmp_path, MODELS, MOVEMENTS)
    assert not all(verify(tmp_path, 2).values())


def test_out_of_scope_edits_are_not_accepted(tmp_path):
    verify = _prepare(tmp_path)
    _submit(tmp_path, MODELS, MOVEMENTS)
    assert verify(tmp_path, 1).get("scope") is False
    (tmp_path / "records.py").write_text("SAMPLES = []", encoding="utf8")
    assert not all(verify(tmp_path, 2).values())
