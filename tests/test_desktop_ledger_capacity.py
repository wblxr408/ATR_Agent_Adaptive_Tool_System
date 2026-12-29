"""Capacity must be earned by an exact model settlement at each tested size."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from test_desktop_frontier_dev import _reports

from scripts import desktop_ledger_capacity as bench
from scripts.desktop_frontier_dev import _expected
from scripts.desktop_ledger_benchmark import _layouts


def test_layout_matches_independent_contract_replay_and_preserves_old_bills() -> None:
    _, source = next((n, d) for n, d in _layouts() if n == "different_contracts")
    rows, params = bench._ledger(64)
    assert params == source[1] and list(rows) == source[0]
    due = _expected((rows, params), "models")
    assert len(due) == 7936 and sum(row[-1] for row in due) == 456776064
    assert [len(bench._ledger(k)[0]) for k in bench.SCALES] == [178560, 357120, 714240, 1428480]


def test_capacity_excludes_missing_and_inaccurate_attempts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    off, auto = tmp_path / "off", tmp_path / "auto"
    off.mkdir()
    auto.mkdir()
    monkeypatch.setattr(bench, "SCALES", (1, 2))
    (off / "models.sql").write_text(_reports()[1], encoding="utf8")
    result = bench.capacity(off, auto)
    assert result["off"]["max_copies"] == 2 and result["off"]["max_rows"] == 2790
    assert result["off"]["passed"] == result["off"]["executed"] == 2
    assert result["auto"]["max_copies"] is None and result["auto"]["executed"] == 0
    assert not result["complete"]
    assert all(
        not r["executed"] for x in result["runs"] for r in x["observations"] if r["arm"] == "auto"
    )
    (auto / "models.sql").write_text("SELECT ?1,?2,?3,'sensitive' FROM samples")
    result = bench.capacity(off, auto)
    assert result["complete"] and result["auto"]["executed"] == 2
    assert result["auto"]["max_copies"] is None and result["auto"]["passed"] == 0
    assert "sensitive" not in json.dumps(result)


def test_interruption_keeps_measured_cost_and_still_runs_larger_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    off, auto = tmp_path / "off", tmp_path / "auto"
    off.mkdir()
    auto.mkdir()
    monkeypatch.setattr(bench, "SCALES", (1, 2))
    (off / "models.sql").write_text(_reports()[1], encoding="utf8")
    (auto / "models.sql").write_text(
        "WITH RECURSIVE x(a) AS (SELECT 1 UNION ALL SELECT a+1 FROM x)"
        " SELECT ?1,?2,?3,sum(a) FROM x"
    )
    result = bench.capacity(off, auto)
    assert [x["copies"] for x in result["runs"]] == [1, 2]
    assert [r["arm"] for x in result["runs"] for r in x["observations"]] == [
        "off",
        "auto",
        "auto",
        "off",
    ]
    assert result["auto"]["executed"] == 2 and result["auto"]["max_rows"] is None
    for run in result["runs"]:
        for row in run["observations"]:
            if row["arm"] == "auto":
                assert row["issue"] == "SQLITE_INTERRUPT" and not row["correct"]
                assert row["vm_steps_estimate"] >= 100000000
                assert 0 < row["sql_ms"] < row["elapsed_ms"]
