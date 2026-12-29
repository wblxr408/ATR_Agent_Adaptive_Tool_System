"""Independent SQLite implementations consumed by the two dashboard widgets."""

import ast
import sqlite3

import pytest

from scripts.desktop_migration import _cases, _grade, task

RESOLVED = """
WITH routed AS (
  SELECT s.*, coalesce(
      (SELECT r.canonical FROM routes r
       WHERE r.client=s.client AND r.source=s.source
         AND r.valid_from<=s.timestamp AND (r.valid_to IS NULL OR r.valid_to>s.timestamp)
       ORDER BY r.valid_from DESC,r.revision DESC LIMIT 1),s.source) AS session_id
  FROM samples s
  WHERE s.client=?1 AND s.timestamp>=?2 AND s.timestamp<?3 AND s.known=1
), ranked AS (
  SELECT *,row_number() OVER (
    PARTITION BY session_id,item ORDER BY timestamp DESC,source ASC
  ) AS seq FROM routed
), ledger AS (
  SELECT session_id,model,input_tokens+output_tokens AS gross,
         max(0,input_tokens-cached_input_tokens)+output_tokens AS net
  FROM ranked WHERE seq=1
)
"""
MODELS = (
    RESOLVED
    + """
SELECT model,sum(gross) AS total_tokens,count(*) AS samples,
       count(DISTINCT session_id) AS sessions,sum(net) AS net_tokens
FROM ledger GROUP BY model ORDER BY net_tokens DESC,model ASC
"""
)
CHARGES = (
    RESOLVED
    + """
, parts AS (
   SELECT session_id,model,sum(net) AS net_tokens FROM ledger GROUP BY session_id,model
), pools AS (
   SELECT *,sum(net_tokens) OVER (PARTITION BY session_id) AS pool FROM parts
), pieces AS (
   SELECT *,max(0,pool-?4) AS bill,
       coalesce(net_tokens*max(0,pool-?4)/pool,0) AS base,
       (net_tokens*max(0,pool-?4))%pool AS fraction
   FROM pools
), numbered AS (
   SELECT *,bill-sum(base) OVER (PARTITION BY session_id) AS left_over,
          row_number() OVER (PARTITION BY session_id ORDER BY fraction DESC,model ASC) AS pos
   FROM pieces
)
SELECT session_id,model,net_tokens,base+(pos<=left_over) AS billed_tokens
FROM numbered ORDER BY session_id,model
"""
)


def _prepare(root):
    spec = task()
    for name, data in spec["files"].items():
        (root / name).write_bytes(data)
    return spec["verify"]


def _submit(root, models=MODELS, charges=CHARGES):
    path = root / "report.py"
    tree = ast.parse(path.read_text(encoding="utf8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
            replacement = {"models": models, "charges": charges}.get(node.targets[0].id)
            if replacement is not None:
                call = next(
                    c
                    for c in ast.walk(node.value)
                    if isinstance(c, ast.Call)
                    and isinstance(c.func, ast.Attribute)
                    and c.func.attr == "execute"
                )
                call.args[0] = ast.Constant(replacement)
    path.write_text(ast.unparse(tree), encoding="utf8")


def test_dashboard_regressions_and_repaired_rollup(tmp_path):
    verify = _prepare(tmp_path)
    broken = verify(tmp_path, 2)
    assert broken["scope"] and broken["export"]
    assert not broken["models_public"] and not broken["charges_public"]
    _submit(tmp_path, charges=None)
    repaired = verify(tmp_path, 1)
    assert repaired["models_public"] and all(repaired.values()), repaired
    assert verify(tmp_path, 2)["charges_public"] is False
    _submit(tmp_path)
    final = verify(tmp_path, 2)
    assert final["charges_public"] and all(final.values()), final


def test_recursive_allocation_is_graded_on_the_same_results(tmp_path):
    verify = _prepare(tmp_path)
    # Generate eligible extra-token positions from each session's residual.
    recursive = CHARGES.replace("WITH routed", "WITH RECURSIVE routed").replace(
        "SELECT session_id,model,net_tokens,base+(pos<=left_over)",
        """, eligible(id,slot,last_slot) AS (
            SELECT DISTINCT session_id,1,left_over FROM numbered
              WHERE typeof(left_over)='integer' AND left_over>0
            UNION ALL SELECT id,slot+1,last_slot FROM eligible WHERE slot<last_slot
        )
        SELECT session_id,model,net_tokens,base+EXISTS(
            SELECT 1 FROM eligible WHERE id=session_id AND slot=pos
        )""",
    )
    _submit(tmp_path, charges=recursive)
    checks = verify(tmp_path, 2)
    assert all(checks.values()), checks
    _submit(tmp_path, charges=recursive.replace("slot=pos", "slot=pos+1"))
    assert verify(tmp_path, 2)["charges_remainders"] is False


def test_recursion_respects_vm_budget_and_does_not_authorize_writes():
    fixture = _cases()["zero"]
    loop = """WITH RECURSIVE forever(n) AS (
        SELECT 0 UNION ALL SELECT n+1 FROM forever
    ) """
    with pytest.raises(sqlite3.Error) as exhausted:
        _grade("charges", loop + "SELECT ?1,?2,?3,?4 FROM forever WHERE n<0", fixture)
    assert exhausted.value.sqlite_errorcode == sqlite3.SQLITE_INTERRUPT
    with pytest.raises(sqlite3.Error) as denied:
        _grade("charges", loop + "DELETE FROM samples WHERE item=?4 RETURNING *", fixture)
    assert denied.value.sqlite_errorcode == sqlite3.SQLITE_AUTH


@pytest.mark.parametrize(
    "widget,old,new,case",
    [
        ("models", "s.timestamp>=?2", "s.timestamp>?2", "bounds"),
        ("models", "s.timestamp<?3", "s.timestamp<=?3", "bounds"),
        ("models", "s.client=?1", "?1 IS NOT NULL", "bounds"),
        ("models", "s.known=1", "1=1", "confirmed"),
        ("models", "r.client=s.client AND", "", "routes"),
        ("models", "r.valid_from<=s.timestamp", "r.valid_from<s.timestamp", "interval"),
        ("models", "r.valid_to>s.timestamp", "r.valid_to>=s.timestamp", "interval"),
        (
            "models",
            "r.valid_from DESC,r.revision DESC",
            "r.revision DESC,r.valid_from DESC",
            "overlap",
        ),
        ("models", "r.revision DESC", "r.revision ASC", "overlap"),
        ("models", "timestamp DESC,source ASC", "timestamp DESC,source DESC", "winner"),
        ("models", "timestamp DESC,source ASC", "timestamp ASC,source ASC", "winner"),
        ("models", "session_id,item", "session_id||':'||item", "collision"),
        ("models", "DISTINCT session_id", "session_id", "repeat"),
        (
            "models",
            "max(0,input_tokens-cached_input_tokens)",
            "input_tokens-cached_input_tokens",
            "floor",
        ),
        ("models", "net_tokens DESC,model ASC", "net_tokens DESC,model DESC", "ties"),
        ("charges", "fraction DESC,model ASC", "fraction DESC,model DESC", "ties"),
        ("charges", "fraction DESC,model ASC", "fraction ASC,model ASC", "remainders"),
        ("charges", "pos<=left_over", "pos<left_over", "remainders"),
        ("charges", "PARTITION BY session_id) AS pool", ") AS pool", "pools"),
        (
            "charges",
            "coalesce(net_tokens*max(0,pool-?4)/pool,0)",
            "net_tokens*max(0,pool-?4)/pool",
            "zero",
        ),
        (
            "charges",
            "(net_tokens*max(0,pool-?4))%pool",
            "net_tokens*1.0*max(0,pool-?4)/pool - cast(net_tokens*1.0*max(0,pool-?4)/pool as integer)",
            "precision",
        ),
    ],
)
def test_blind_data_rejects_functional_regressions(tmp_path, widget, old, new, case):
    verify = _prepare(tmp_path)
    _submit(
        tmp_path,
        MODELS.replace(old, new) if widget == "models" else MODELS,
        CHARGES.replace(old, new) if widget == "charges" else CHARGES,
    )
    checks = verify(tmp_path, 2)
    assert checks["scope"] and not checks[widget + "_" + case], checks
    other = "models" if widget == "charges" else "charges"
    assert all(value for k, value in checks.items() if k.startswith(other + "_"))


def test_no_candidate_code_or_database_writes(tmp_path):
    verify = _prepare(tmp_path)
    _submit(tmp_path, models="DELETE FROM samples RETURNING *")
    checks = verify(tmp_path, 2)
    assert checks["charges_public"] and not checks["models_public"]
    _submit(tmp_path)
    report = tmp_path / "report.py"
    marker = tmp_path / "marker"
    marker.write_text("ok")
    report.write_text(
        f"open({str(marker)!r}, 'w').write('changed')\n" + report.read_text(encoding="utf8"),
        encoding="utf8",
    )
    assert not verify(tmp_path, 2)["scope"] and marker.read_text() == "ok"
    (tmp_path / "export.py").write_text("raise RuntimeError()")
    assert not verify(tmp_path, 2)["export"]
