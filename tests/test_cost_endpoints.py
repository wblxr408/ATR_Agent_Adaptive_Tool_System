"""Exercise consumer CSV and SQL results with independent small designs."""

import csv
import json
import sqlite3

import pytest
from test_workbench import invoke


def ledger():
    rows = []
    for trial, (batch, task, delta) in enumerate(
        [("one", "foo", 5), ("one", "bar", 2), ("two", "foo", 1), ("two", "baz", 4)]
    ):
        for side in ("left", "right"):
            value = 10 + (delta if side == "left" else 0)
            rows.append(
                dict(
                    batch=batch,
                    name=task,
                    arm=side,
                    controls=["m"],
                    trial=trial,
                    checks={"correct": True},
                    passed=True,
                    elapsed_ms=value * 2,
                    usage=dict(input_tokens=value, cached_input_tokens=3, output_tokens=3),
                    first_usage=dict(input_tokens=3, cached_input_tokens=2, output_tokens=1),
                )
            )
    return rows


def run_table(tmp_path, inputs, mode, *args):
    (tmp_path / "usage.json").write_text(json.dumps(inputs))
    result = invoke(
        tmp_path, "cost", "usage.json", "left", "right", mode, *args, "-o", "result.csv"
    )
    assert result.returncode == 0, result.stderr
    with (tmp_path / "result.csv").open(encoding="utf8", newline="") as stream:
        header, *rows = csv.reader(stream)
    assert json.loads(result.stdout)["rows"] == len(rows)
    return {tuple(row[:2]): row[2:] for row in rows}


def test_usage_units_include_failures_and_keep_missing_denominator_blank(tmp_path):
    rows = ledger()
    rows[0]["passed"] = rows[2]["passed"] = False
    out = run_table(tmp_path, rows, "units")
    assert [float(x) for x in out["all", "left"]] == [4, 3, 2, 52, 44, 64, 104, 26, 32, 52]
    assert out["one", "left"][-3:] == ["", "", ""]


def test_delivered_csv_is_independently_reconciled_and_summary_covers_deletions(tmp_path):
    (tmp_path / "usage.json").write_text(json.dumps(ledger()))
    result = invoke(
        tmp_path,
        "cost",
        "usage.json",
        "left",
        "right",
        "balanced",
        "--alpha",
        "0.25",
        "-o",
        "results.csv",
    )
    out = json.loads(result.stdout)
    assert out.get("verified_rows") == 12
    assert out["deletions"]["total"]["p_range"] == [0.5, 0.5]
    assert out["deletions"]["ms"]["difference_range"] == [5, 7]
    with (tmp_path / "results.csv").open(encoding="utf8") as stream:
        assert len(list(csv.DictReader(stream))) == 12


def test_miscalculated_delivery_is_never_published(tmp_path, monkeypatch, capsys):
    import sys

    from atr import cost_endpoints, workbench

    monkeypatch.chdir(tmp_path)
    (tmp_path / "usage.json").write_text(json.dumps(ledger()))
    calc = cost_endpoints.outcomes

    def wrong(*args):
        rows = calc(*args)
        rows[1][5] += 1
        return rows

    monkeypatch.setattr(cost_endpoints, "outcomes", wrong)
    monkeypatch.setattr(
        sys, "argv", ["wb", "cost", "usage.json", "left", "right", "units", "-o", "bad.csv"]
    )
    assert workbench.main() == 2
    assert not capsys.readouterr().out
    assert not list(tmp_path.glob("*.csv"))


def test_clustered_holm_recomputes_denominator_and_drops_invalid_assignments(tmp_path):
    rows = ledger()
    for r in rows:
        r["passed"] = (r["name"] == "foo") == (r["arm"] == "left")
    out = run_table(tmp_path, rows, "cluster")
    # Two assignments put every success in the same arm. The others retain both.
    assert list(map(int, out["all", "total"][:2])) == [3, 6]
    assert float(out["all", "total"][3]) == 6
    assert float(out["two", "ms"][3]) == 14
    assert len(out) == 9


@pytest.mark.parametrize("strict", [False, True])
def test_task_means_count_ties_before_strict_decision(tmp_path, strict):
    args = ["--alpha", "0.25"] + (["--strict"] if strict else [])
    out = run_table(tmp_path, ledger(), "balanced", *args)
    assert list(map(float, out["all", "ms"])) == [4, 3, 6, 2, 2, 0.25, int(not strict)]
    assert list(map(float, out["foo", "noncached"])) == [2, 2, 3, 2, 2, 0.5, 0]


def test_composite_allowance_sql_exposed_to_desktop(tmp_path):
    result = invoke(tmp_path, "split", "pool", "site,tier", "day", "amount", "allowance", "share")
    assert result.returncode == 0, result.stderr
    with sqlite3.connect(":memory:") as db:
        db.execute("CREATE TABLE pool(site,tier,day,amount,allowance)")
        db.executemany(
            "INSERT INTO pool VALUES(?,?,?,?,?)",
            [(1, None, 1, 5, 3), (1, None, 2, 5, 3), (1, "", 1, 9, 10)],
        )
        assert db.execute(result.stdout.decode()).fetchall() == [
            (1, None, 1, 5, 4),
            (1, None, 2, 5, 3),
            (1, "", 1, 9, 0),
        ]


@pytest.mark.parametrize("problem", ["missing", "cache", "uncoupled", "controls", "injection"])
def test_inconsistent_ledger_yields_no_result(tmp_path, problem):
    rows = ledger()
    if problem == "missing":
        del rows[2]["elapsed_ms"]
    elif problem == "uncoupled":
        rows.pop()
    elif problem == "cache":
        rows[0]["usage"]["cached_input_tokens"] = 100
    elif problem == "controls":
        rows[2]["controls"] = ["other"]
    else:
        rows[0]["batch"] = rows[1]["batch"] = "=hidden()"
    (tmp_path / "usage.json").write_text(json.dumps(rows))
    result = invoke(tmp_path, "cost", "usage.json", "left", "right", "units", "-o", "out.csv")
    assert result.returncode and not result.stdout and not list(tmp_path.glob("*.csv"))
