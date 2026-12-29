"""Work on a settlement export without loading its literals into model context."""

import json
from pathlib import Path

import pytest
from test_workbench import invoke

from scripts.desktop_frontier_dev import _cases, _export, _grade, _replay


def test_update_and_remove_managed_desktop_guide(tmp_path: Path) -> None:
    from atr.desktop_workflows import configure, guide

    old = guide(prior_subsplit=True)
    target = tmp_path / "AGENTS.md"
    target.write_bytes(b"one" + old + b"two")
    assert configure(tmp_path, True)
    assert target.read_bytes() == b"one" + guide() + b"two"
    assert len(guide()) < len(old)
    assert configure(tmp_path, False)
    assert target.read_bytes() == b"onetwo"


def test_layout_never_exposes_sensitive_fields_or_values(tmp_path: Path) -> None:
    (tmp_path / "source.py").write_text(
        'SCHEMA="CREATE TABLE contacts(id INTEGER PRIMARY KEY, employee_name TEXT);"\n'
        'CONTACTS=[(1,"private")]\n'
    )
    result = invoke(tmp_path, "sql", "source.py", "--layout")
    assert result.returncode != 0 and not result.stdout


def test_inspect_a_large_literal_without_disclosing_the_ledger(tmp_path: Path) -> None:
    (tmp_path / "ledger.py").write_bytes(_export())
    result = invoke(tmp_path, "sql", "ledger.py", "--layout")
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert data["tables"]["samples"]["pk"] == ["id"]
    assert data["tables"]["samples"]["fields"]["contract_credit"] == "INTEGER"
    assert data["literal_rows"]["SAMPLES"] == 1395
    assert data["parameter_count"] == 3
    first, last = data["documentation_lines"]
    doc = _export().decode().splitlines()[first - 1 : last]
    assert any("contract_credit" in line for line in doc)
    assert not any("SAMPLES = [" in line for line in doc)
    assert len(result.stdout) < 1024
    assert all(
        value not in result.stdout for value in (b"research", b"east", b"campus", b"2026-10")
    )


def test_layout_does_not_import_or_execute_code(tmp_path: Path) -> None:
    (tmp_path / "source.py").write_text(
        'raise RuntimeError("never import")\n'
        'SCHEMA="CREATE TABLE facts(id INTEGER PRIMARY KEY, x TEXT);"\n'
        'FACTS=[(1, "private"), (2, "other")]\n'
    )
    result = invoke(tmp_path, "sql", "source.py", "--layout")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["literal_rows"] == {"FACTS": 2}
    assert b"private" not in result.stdout


@pytest.mark.parametrize(
    "ddl",
    [
        "-- CREATE TABLE old(id INTEGER);\nCREATE TABLE live(id INTEGER);",
        "CREATE TABLE live(id INTEGER); SELECT 'CREATE TABLE fake(id INTEGER);';",
        "CREATE TABLE live(id INTEGER); CREATE TABLE LIVE(id TEXT);",
        "CREATE TABLE live(id INTEGER,PRIMARY KEY(id /* detail */));",
    ],
)
def test_no_layout_from_partial_or_ambiguous_ddl(tmp_path: Path, ddl: str) -> None:
    (tmp_path / "source.py").write_text(f"SCHEMA={ddl!r}\n")
    result = invoke(tmp_path, "sql", "source.py", "--layout")
    assert result.returncode and not result.stdout


@pytest.mark.parametrize(
    "doc",
    ['"""rule"""; FACTS=[(1,"private")]', '"""rule""" # private', repr("x" * 8000)],
    ids=["same-line-data", "comment", "long-doc"],
)
def test_no_documentation_hint_that_spills_into_sample(tmp_path: Path, doc: str) -> None:
    (tmp_path / "source.py").write_text(
        doc + '\nSCHEMA="CREATE TABLE facts(id INTEGER PRIMARY KEY, x TEXT);"\n'
    )
    result = invoke(tmp_path, "sql", "source.py", "--layout")
    assert result.returncode == 0, result.stderr
    layout = json.loads(result.stdout)
    assert "documentation_lines" not in layout
    assert layout["tables"]["facts"]["pk"] == ["id"]


def test_layout_marks_unsafe_tail_even_for_multibyte_and_crlf(tmp_path: Path) -> None:
    values = 'FACTS=[(1,"' + "月" * 4096 + '")]'
    lines = [
        '"""Read this settlement rule."""',
        'SCHEMA="CREATE TABLE facts(id INTEGER PRIMARY KEY, x TEXT);"',
        values,
    ]
    (tmp_path / "source.py").write_bytes(("\r\n".join(lines) + "\r\n").encode())
    result = invoke(tmp_path, "sql", "source.py", "--layout")
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert data["documentation_lines"] == [1, 1]
    assert data.get("skip_longest_line") == {"line": 3, "chars": len(values)}
    assert data["line_count"] == 3
    assert "月" not in result.stdout.decode()


@pytest.mark.parametrize(
    "tail",
    [
        'FACTS.append((9,"new"))',
        "FACTS=[]",
        "FACTS=[(1,unknown)]",
        "FACTS=[(1,)]",
    ],
)
def test_never_publish_unverified_literal_counts(tmp_path: Path, tail: str) -> None:
    (tmp_path / "source.py").write_text(
        'SCHEMA="CREATE TABLE facts(id INTEGER PRIMARY KEY, x TEXT);"\n'
        + ('FACTS=[(1,"private")]\n' if tail.startswith("FACTS.") or tail == "FACTS=[]" else "")
        + tail
    )
    result = invoke(tmp_path, "sql", "source.py", "--layout")
    assert result.returncode or "FACTS" not in json.loads(result.stdout)["literal_rows"]


@pytest.mark.parametrize(
    "args",
    [
        ("sql", "ledger.py", "--layout", "--check", "x"),
        ("sql", "ledger.py", "--layout", "-q", "x"),
        ("sql", "../ledger.py", "--layout"),
        ("sql", "ledger.py", "ledger.py", "--layout"),
    ],
)
def test_no_widening_of_input_scope_or_execution(tmp_path: Path, args: tuple[str, ...]) -> None:
    (tmp_path / "ledger.py").write_bytes(_export())
    result = invoke(tmp_path, *args)
    assert result.returncode and not result.stdout


@pytest.mark.parametrize("extra", [(), ("--integer-source",)])
def test_two_stage_sql_with_conflicts_sparse_allowances_and_exact_ties(
    tmp_path: Path, extra: tuple[str, ...]
) -> None:
    args = (
        "split",
        "raw",
        "batch,contract",
        "project",
        "net_tokens",
        "contract_credit",
        "billed_tokens",
    )
    report = invoke(
        tmp_path,
        *args,
        "--sparse-credit",
        "--subsplit",
        "model",
        "project_credit",
        "--nulls-last",
        *extra,
    )
    assert report.returncode == 0, report.stderr
    sql = (
        """WITH raw AS (
        SELECT batch,contract,project,model,
               max(input_tokens-cached_input_tokens,0)+output_tokens AS net_tokens,
               contract_credit,project_credit
        FROM samples WHERE region=?1 AND batch>=?2 AND batch<?3 AND known=1
    ) SELECT * FROM ("""
        + report.stdout.decode()
        + ")"
    )
    for name, ledger in dict(_cases(), public=_replay()).items():
        assert _grade(ledger, sql, "models"), name
    invalid = invoke(tmp_path, *args, "--subsplit", "model", "project_credit")
    assert invalid.returncode and not invalid.stdout


@pytest.mark.parametrize("name", ["projects", "models"])
def test_capture_split_after_user_cte_without_rewriting_sql(tmp_path: Path, name: str) -> None:
    nested = ("--subsplit", "model", "project_credit", "--nulls-last") if name == "models" else ()
    report = invoke(
        tmp_path,
        "split",
        "raw",
        "batch,contract",
        "project",
        "net_tokens",
        "contract_credit",
        "billed_tokens",
        "--sparse-credit",
        "--integer-source",
        "--after-cte",
        *nested,
    )
    assert report.returncode == 0, report.stderr
    sql = """WITH RECURSIVE raw AS (
        SELECT batch,contract,project,model,
               max(input_tokens-cached_input_tokens,0)+output_tokens AS net_tokens,
               contract_credit,project_credit
        FROM samples WHERE region=?1 AND batch>=?2 AND batch<?3 AND known=1
    )
    """ + report.stdout.decode()
    for label, ledger in dict(_cases(), public=_replay()).items():
        assert _grade(ledger, sql, name), label
