"""Independent acceptance of actual pre- and post-fix frozen ledger SQL."""

import json
from pathlib import Path

import pytest

from scripts import desktop_ledger_acceptance as acceptance
from scripts import desktop_study as study
from scripts.desktop_ledger_acceptance import assess


def _pair(root: Path, tag: str) -> tuple[str, str]:
    archive = Path(__file__).resolve().parents[1] / "docs" / "ledger-queries.json"
    pair = json.loads(archive.read_bytes())[tag]
    cases = []
    for arm in ("off", "auto"):
        case = study.prepare(root, "frontier_dev")["dir"]
        cases.append(case)
        for report, sql in pair[arm].items():
            (root / case / (report + ".sql")).write_bytes(sql.encode())
        study.capture(root, case, 2)
    return cases[0], cases[1]


def test_e_passes_correctness_but_cost_regression_blocks_reuse(tmp_path: Path) -> None:
    off, auto = _pair(tmp_path, "e")
    result = assess(tmp_path, off, auto)
    assert all(row["correct"] for run in result["runs"] for row in run["observations"])
    assert result.get("blocking") is True and result["state"] == "regression"
    assert any(
        f["code"] == "vm_regression"
        and f["layout"] == "different_contracts"
        and f["report"] == "models"
        for f in result["findings"]
    )
    assert result["capacity"] is None
    assert len(result["runs"]) == 8
    assert all(len(r["observations"]) == 4 for r in result["runs"])


def test_replay_uses_frozen_files_and_keeps_independent_stress_results(tmp_path: Path) -> None:
    off, auto = _pair(tmp_path, "h13")
    (tmp_path / auto / "models.sql").write_text("DROP TABLE samples")
    result = assess(tmp_path, off, auto)
    assert result["all_correct"] is True
    rows = {(r["layout"], r["report"]): r for r in result["runs"]}
    assert rows["different_contracts", "models"]["rows"] == 89280
    assert rows["mixed_wide", "models"]["due"] > 2**63
    assert rows["late_conflict", "models"]["expected"] == 0
    assert rows["late_conflict", "projects"]["expected"] > 0
    assert result["blocking"] is False
    assert not any(v in json.dumps(result) for v in (off, auto, str(tmp_path), "WITH RECURSIVE"))


@pytest.mark.parametrize("invalid", ["same", "escape", "fixture", "scope", "mode"])
def test_refuse_nonpaired_or_unbound_inputs(tmp_path: Path, invalid: str) -> None:
    off, auto = _pair(tmp_path, "h14")
    folder = study._folder(tmp_path, Path(auto), 2)
    if invalid == "same":
        auto = off
    elif invalid == "escape":
        auto = str(folder)
    elif invalid == "fixture":
        (folder / "export.py").write_text('raise RuntimeError("private")')
    elif invalid == "scope":
        (folder / "extra.py").write_text('raise RuntimeError("private")')
    args = {"full": "no"} if invalid == "mode" else {}
    captured = []
    result = assess(tmp_path, off, auto, _captured=captured, **args)
    assert not captured
    assert result["state"] == "incomplete" and result["blocking"]
    assert not result["runs"] and result["capacity"] is None
    assert "private" not in json.dumps(result)


def test_adoption_uses_exact_evaluated_queries_after_archive_swap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    off, auto = _pair(tmp_path, "h13")
    folder = study._folder(tmp_path, Path(auto), 2)
    expected = [(folder / f"{name}.sql").read_bytes() for name in ("projects", "models")]
    real_screen = acceptance._screen

    def swap_after_grading(pair: dict) -> dict:
        report = real_screen(pair)
        (folder / "models.sql").write_bytes(b"SELECT 'private replacement'")
        return report

    monkeypatch.setattr(acceptance, "_screen", swap_after_grading)
    captured: list[bytes] = []
    result = assess(tmp_path, off, auto, _captured=captured)
    assert result["all_correct"]
    assert captured == expected
    assert all(v not in json.dumps(result) for v in ("WITH RECURSIVE", "private replacement"))
    stale = assess(tmp_path, off, auto, _captured=captured)
    assert stale["state"] == "incomplete" and captured == expected


def test_invalid_query_cannot_win_on_latency_or_access_metadata(tmp_path: Path) -> None:
    off, auto = _pair(tmp_path, "h13")
    folder = study._folder(tmp_path, Path(auto), 2)
    (folder / "projects.sql").write_text("SELECT ?1,?2,?3 FROM sqlite_schema")
    result = assess(tmp_path, off, auto)
    assert result["state"] == "regression" and result["blocking"]
    assert not result["all_correct"]
    for run in result["runs"]:
        if run["report"] == "projects":
            assert run["saving"] is None
            for row in run["observations"]:
                if row["arm"] == "auto":
                    assert row["issue"] == "SQLITE_AUTH"


def test_full_screen_retains_small_layout_loss(tmp_path, monkeypatch):
    docs = Path(__file__).resolve().parents[1] / "docs"
    off, auto = _pair(tmp_path, "f9")
    monkeypatch.setattr(
        acceptance,
        "benchmark",
        lambda *_: json.loads((docs / "ledger-f9-oracle.json").read_bytes()),
    )
    monkeypatch.setattr(
        acceptance,
        "capacity",
        lambda *_: json.loads((docs / "ledger-f9-capacity.json").read_bytes()),
    )
    result = assess(tmp_path, off, auto, full=True)
    assert result["blocking"]
    assert any(
        r["code"] == "vm_regression" and r["layout"] == "mixed_wide" and r["report"] == "projects"
        for r in result["findings"]
    )


@pytest.mark.parametrize("tag", ["e", "h13"])
def test_full_replay_distinguishes_capacity_loss_gain_and_noise(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tag: str
) -> None:
    # The existing 1.4M-row receipts exercise the decision without performing
    # another capacity run during CI. The small live tests above run real SQL.
    docs = Path(__file__).resolve().parents[1] / "docs"
    off, auto = _pair(tmp_path, tag)

    def replay(left: Path, right: Path, phase: str) -> dict:
        assert left != right and left.parent == right.parent
        for folder in (left, right):
            assert {p.name for p in folder.iterdir()} == {"models.sql", "projects.sql"}
        return json.loads((docs / f"ledger-{tag}-{phase}.json").read_bytes())

    monkeypatch.setattr(acceptance, "benchmark", lambda a, b: replay(a, b, "oracle"))
    monkeypatch.setattr(acceptance, "capacity", lambda a, b: replay(a, b, "capacity"))
    result = assess(tmp_path, off, auto, full=True)
    scales = {f["rows"]: f["code"] for f in result["findings"] if f["metric"] == "capacity"}
    if tag == "e":
        assert scales == {714240: "capacity_loss", 1428480: "shared_limit"}
        assert result["blocking"]
        assert any(f["code"] == "sql_regression" for f in result["findings"])
    else:
        assert scales == {1428480: "capacity_gain"}
        assert result["state"] == "observe" and not result["blocking"]
        assert any(f["code"] == "variation" for f in result["findings"])
