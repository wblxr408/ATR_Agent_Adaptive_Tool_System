"""Public accuracy and performance reports on frozen SQL, including failed attempts."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from test_desktop_frontier_dev import _reports

from scripts import desktop_ledger_benchmark as study
from scripts.desktop_frontier_dev import _cases, _expected
from scripts.desktop_ledger_benchmark import sample


def test_replay_separates_query_from_setup_and_measures_real_vm_work() -> None:
    row = sample(_cases()["public"], _reports()[1], "models")
    assert row["correct"] and not row["issue"]
    assert 0 < row.get("sql_ms", 0) < row["elapsed_ms"]
    assert row["vm_steps_estimate"] >= 1000


def test_failed_or_inexact_queries_never_gain_a_speed_advantage() -> None:
    rows = _cases()["wide_models"]
    wrong = sample(rows, "SELECT ?1,?2,?3 FROM samples", "projects")
    assert not wrong["correct"] and wrong["issue"] == "incorrect_result"
    denied = sample(rows, "SELECT ?1,?2,?3 FROM sqlite_schema", "projects")
    assert not denied["correct"] and denied["issue"] == "SQLITE_AUTH"
    interrupted = sample(
        rows,
        "WITH RECURSIVE x(a) AS (SELECT 1 UNION ALL SELECT a+1 FROM x)"
        " SELECT ?1,?2,?3,sum(a) FROM x",
        "models",
    )
    assert interrupted["issue"] == "SQLITE_INTERRUPT"
    assert interrupted["vm_steps_estimate"] >= 5_000_000


def test_fixed_layouts_reproduce_old_totals_and_cross_group_64_bit_limits() -> None:
    shared, separate, mixed, conflict = (ledger for _, ledger in study._layouts())
    assert len(shared[0]) == len(separate[0]) == 89280
    for level, old_count, old_due, copies_count, copies_due in (
        ("projects", 42, 1175520552, 2688, 790666432),
        ("models", 124, 1169255118, 7936, 456776064),
    ):
        for ledger, count, due in (
            (shared, old_count, old_due),
            (separate, copies_count, copies_due),
        ):
            rows = _expected(ledger, level)
            assert len(rows) == count and sum(r[-1] for r in rows) == due
        accurate = _expected(mixed, level)
        assert sum(r[-2] for r in accurate) - sum(
            r[-2] for r in _expected(separate, level)
        ) == 64 * (2**63 - 1)
        assert _expected(conflict, level) == (accurate if level == "projects" else [])


def test_measurement_keeps_failures_without_publishing_a_false_speedup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    off, auto = tmp_path / "original", tmp_path / "candidate"
    for root in [off, auto]:
        root.mkdir()
        for report, sql in zip(("projects", "models"), _reports(), strict=True):
            (root / (report + ".sql")).write_text(sql, encoding="utf8")
    (auto / "models.sql").write_text("SELECT ?1,?2,?3 FROM PRIVATE_SENTINEL")
    monkeypatch.setattr(study, "_layouts", lambda: [("different_contracts", _cases()["public"])])
    result = study.benchmark(off, auto, repeats=2)
    good, failed = result["runs"]
    assert [(r["arm"], r["trial"]) for r in good["observations"]] == [
        ("off", 1),
        ("auto", 1),
        ("auto", 2),
        ("off", 2),
    ]
    assert all(r["correct"] for r in good["observations"])
    assert sum(r["correct"] for r in failed["observations"]) == 2
    assert result.get("improved") is False
    assert failed["saving"] is None and failed["auto"]["median"] is None
    assert failed["off"]["median"]["sql_ms"] > 0
    assert "PRIVATE_SENTINEL" not in json.dumps(result) and "candidate" not in json.dumps(result)
    (auto / "models.sql").unlink()
    missing = study.benchmark(off, auto, repeats=2)
    assert missing["runs"][1]["auto"]["correct"] == 0
    assert missing["runs"][1]["observations"][0]["issue"] == "unavailable_input"
    with pytest.raises(ValueError):
        study.benchmark(off, auto, repeats=0)
