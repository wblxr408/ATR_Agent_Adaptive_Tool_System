"""Exercise the generated allocation as installed in a report, not just standalone."""

import json

import pytest
from test_desktop_migration import MODELS, RESOLVED, _prepare, _submit
from test_desktop_precision import UNSAFE_PRODUCT
from test_workbench import invoke

from atr.apportion import statement
from atr.query_evidence import evidence
from atr.sql_preview import preview
from scripts.desktop_dev import _schema
from scripts.desktop_precision import _fixtures, verify


@pytest.mark.parametrize("fixture", _fixtures().values(), ids=_fixtures().keys())
def test_sql_preview_does_not_hide_overflow_by_redacting_billed_tokens(fixture):
    samples, _, params = fixture
    files = {
        "export.py": f"SCHEMA={_schema()!r}\nSAMPLES={samples!r}\nPARAMS={params!r}".encode(),
        "report.py": f"charges = db.execute({UNSAFE_PRODUCT!r}, PARAMS)".encode(),
    }
    assert preview(files, ["charges"]) == {}


def test_installed_split_reconciles_both_widgets_without_restating_the_query(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    grade = _prepare(tmp_path)
    _submit(tmp_path, models=MODELS, charges=None)
    assert all(grade(tmp_path, 1).values())
    generated = invoke(
        tmp_path, "split", "parts", "session_id", "model", "net_tokens", "4", "billed_tokens"
    )
    assert generated.returncode == 0
    prefix = (
        RESOLVED
        + """
    , parts AS (
       SELECT session_id,model,sum(net) AS net_tokens FROM ledger GROUP BY session_id,model
    ), """
    )
    sql = generated.stdout.decode().replace("WITH RECURSIVE", prefix, 1)
    _submit(tmp_path, charges=sql)
    assert all(grade(tmp_path, 2).values())
    assert all(verify(tmp_path).values())
    check = invoke(tmp_path, "sql", "report.py", "export.py", "--check", "models", "charges")
    assert check.returncode == 0, check.stderr
    result = json.loads(check.stdout)
    assert result["charges"]["totals"]["net_tokens"] == result["models"]["totals"]["net_tokens"]
    assert result["charges"]["allocation"]["groups"] > 0
    assert result["charges"]["allocation"]["verified"] is True
    assert result["charges"]["examples"] == []
    files = {k: (tmp_path / k).read_bytes() for k in ("report.py", "export.py")}
    info = evidence("核对 charges 查询中按最大余数分摊的方式", files)
    query = info["queries"][0]
    assert query["allocation"] == {"method": "largest_remainder", "allowance": 4}
    assert len(query["sql"]) < 500 and query["partial"] is True


SQL = statement("weights", "tenant", "model", "net_tokens", 1, "billed_tokens")


def _check(rows, allowance, sql=SQL):
    fixtures = f"""
SCHEMA = 'CREATE TABLE weights(tenant TEXT, model TEXT, net_tokens INTEGER)'
PARAMS = ({allowance!r},)
WEIGHTS = {rows!r}
"""
    return preview(
        {
            "fixture.py": fixtures.encode(),
            "app.py": f"items = db.execute({sql!r}, PARAMS)".encode(),
        },
        ["items"],
    )


def test_verified_split_survives_overflow_ties_and_zero_without_identifiers():
    rows = [
        ("sensitive-id", "A", 10_000_000_000),
        ("sensitive-id", "B", 20_000_000_000),
        ("tie", None, 4_000_000_000),
        ("tie", "", 4_000_000_000),
        ("nil", "zero", 0),
    ]
    result = _check(rows, 7_000_000_001)["items"]
    assert result["count"] == 5
    assert result["totals"] == {"net_tokens": 38_000_000_000, "billed_tokens": 23_999_999_998}
    assert result["allocation"] == {"groups": 3, "verified": True}
    assert "sensitive-id" not in str(result)
    assert _check([("a", "p", 2**63 - 1)], 0)["items"]["totals"]["billed_tokens"] == 2**63 - 1


def test_a_plausible_sample_is_not_a_proof_of_safe_allocation():
    sql = """SELECT tenant,model,SUM(net_tokens) AS net_tokens,
                    MAX(0,SUM(net_tokens)-?1) AS billed_tokens
             FROM weights GROUP BY tenant,model"""
    result = _check([("g", "a", 12)], 3, sql)["items"]
    assert result["allocation"]["verified"] is False
    assert result["totals"]["billed_tokens"] == 9


def test_subquery_can_consume_generator_verbatim_without_retyping_sql():
    query = (
        "WITH src AS (SELECT * FROM weights) SELECT * FROM ("
        + SQL.replace('FROM "weights"', 'FROM "src"')
        + ")"
    )
    result = _check([("g", "a", 10), ("g", None, 10)], 1, query)
    assert result["items"]["totals"]["billed_tokens"] == 19
    assert result["items"]["allocation"] == {"groups": 1, "verified": True}


def test_reformatted_split_is_reconciled_without_accepting_a_different_operator():
    sql = (
        SQL.replace('"', "")
        .replace(",", ", ")
        .replace("n-?1", "n - ?1")
        .replace("r DESC, k)", "r DESC, k ASC)")
        .replace("ORDER BY g, k", "ORDER BY g ASC, k ASC")
        .replace("pos<=extra", "pos <= extra")
    )
    rows = [("g", None, 10), ("g", "B", 10), ("g", "C", 10)]
    result = _check(rows, 1, sql)
    assert result.get("items", {}).get("allocation") == {"groups": 1, "verified": True}
    assert result["items"]["totals"]["billed_tokens"] == 29
    for wrong in (
        sql.replace("pos <= extra", "pos < extra"),
        sql.replace("k ASC)", "k DESC)"),
        sql.replace("r DESC", "r ASC"),
        sql.replace("q+", "q-"),
        sql + " LIMIT 1",
    ):
        assert _check(rows, 1, wrong) == {}


def test_independent_review_catches_ties_reordered_by_inherited_collation():
    # The generated SQL is intact and the total is right. The inherited ordering
    # nevertheless gives the last unit to 'a' instead of 'Z'.
    query = "WITH src AS (SELECT tenant,model COLLATE NOCASE AS model,net_tokens FROM weights), "
    query += SQL.replace('FROM "weights"', 'FROM "src"').removeprefix("WITH RECURSIVE")
    assert _check([("g", "a", 10), ("g", "Z", 10)], 1, query) == {}


def test_case_variants_of_billing_headers_cannot_hide_floating_point_amounts():
    query = """SELECT tenant,model,SUM(net_tokens) AS NET_TOKENS,
                     SUM(net_tokens)*1.0-?1 AS BILLED_TOKENS
              FROM weights GROUP BY tenant,model"""
    assert _check([("a", "k", 2**63 - 1)], 1, query) == {}


@pytest.mark.parametrize(
    ("weights", "free"),
    [
        ([("a", None, 2), ("a", None, 2)], 1),
        ([("a", None, -1)], 0),
        ([("a", "p", 1)], -1),
        ([("a", "p", 1)], 0.5),
        ([("a", "p", 1.5)], 1),
        ([("a", "p", None)], 1),
    ],
)
def test_unverifiable_contract_never_marks_success(weights, free):
    assert _check(weights, free) == {}


@pytest.mark.parametrize(
    "query",
    [
        SQL.replace("pos<=extra", "pos<extra"),
        SQL.replace("WITH RECURSIVE", "WITH RECURSIVE atr_parts AS (SELECT 1),"),
        SQL.replace(
            "WITH RECURSIVE",
            "WITH RECURSIVE t(i) AS (SELECT 0 UNION ALL SELECT i+1 FROM t WHERE i<3), other AS (SELECT * FROM t),",
        ).replace('FROM "weights"', 'FROM "weights" JOIN other'),
        SQL.replace(
            "WITH RECURSIVE",
            "WITH loop(i) AS (SELECT 0 UNION ALL SELECT i+1 FROM loop WHERE i<3), w AS (SELECT * FROM weights, loop),",
        ).replace('FROM "weights"', 'FROM "w"'),
        SQL.replace('"tenant"', '"missing"'),
    ],
)
def test_modified_recursion_or_missing_column_is_not_a_generated_plan(query):
    assert _check([("x", None, 13)], 3, query) == {}
