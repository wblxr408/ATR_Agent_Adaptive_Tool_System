"""Numerical acceptance of independently delivered pairs, deletions and common support."""

from __future__ import annotations

from pathlib import Path

from scripts.desktop_scale_sci import task

# Fixed reference values from separate per-success rank counting and exact
# assignment comparisons. Do not regenerate these fixtures from the grader.
LEDGER = """样本,候选,配对,任务,基准成功,候选成功,总量,非缓存,耗时
all,present,15,12,15,15,0.68675892,-0.01332273,0.53505313
final,present,12,12,12,12,0.74478056,-0.05755456,0.59189987
final,auto,19,17,19,19,0.32794650,0.51891632,0.32868644
all,auto,40,23,37,39,0.32963952,0.48476204,0.33434036
"""
HEADER = "样本,候选,非缓存降幅,耗时降幅,原始非缓存,原始耗时,校正非缓存,校正耗时,建议\n"
ALL = "all,auto,0.48476204,0.33434036,0.00000012,0.00014102,0.00000048,0.00042307,1\n"
REPORT = "report,auto,0.40662274,0.21686652,0.00000024,0.00026417,0.00000095,0.00079250,0\n"
COMMON = "all,auto,0.85726752,0.90176476,0.00024414,0.00024414,0.00097656,0.00097656,1\n"


def _setup(root: Path) -> None:
    (root / "archive.csv").write_bytes(task()["files"]["archive.csv"])
    (root / "ledger.csv").write_text(LEDGER, encoding="utf-8-sig")


def test_unmatched_trials_and_duplicates_cannot_count_as_new_controls(tmp_path: Path) -> None:
    _setup(tmp_path)
    assess = task()["verify"]
    assert all(assess(tmp_path, 1).values())
    budget = tmp_path / "ledger.csv"
    budget.write_text(LEDGER.replace("40,23", "41,23"), encoding="utf-8")
    result = assess(tmp_path, 1)
    assert not all(result.values()), "The mixed configuration must not be paired"
    assert [k for k, passed in result.items() if not passed] == ["ledger.all.auto.pairs"]
    budget.write_text(LEDGER + LEDGER.splitlines()[-1], encoding="utf-8")
    assert not assess(tmp_path, 1)["ledger.rows"]


def test_adjustment_and_success_are_independent_gates(tmp_path: Path) -> None:
    _setup(tmp_path)
    assess = task()["verify"]
    results = tmp_path / "verdict.csv"
    results.write_text(HEADER + ALL + REPORT, encoding="utf-8")
    score = assess(tmp_path, 2)
    assert not all(score.values()), "Partial scenario lists cannot pass"
    for cut in ("all", "report"):
        subset = [v for k, v in score.items() if k.startswith(f"verdict.{cut}.auto.")]
        assert len(subset) == 7 and all(subset)
    results.write_text(HEADER + ALL + REPORT[:-2] + "1\n", encoding="utf-8")
    assert not assess(tmp_path, 2)["verdict.report.auto.recommend"]


def test_intersection_is_on_complete_keys_not_a_set_of_names(tmp_path: Path) -> None:
    _setup(tmp_path)
    (tmp_path / "verdict.csv").write_text(HEADER + ALL + REPORT, encoding="utf-8")
    common = tmp_path / "common.csv"
    common.write_text(HEADER + ALL, encoding="utf-8")
    assess = task()["verify"]
    score = assess(tmp_path, 3)
    assert not all(score.values()), "Reusing the larger matched support must fail"
    assert not score["common.all.auto.net"]
    assert "common.report.auto.net" not in score
    common.write_text(HEADER + COMMON, encoding="utf-8")
    valid = assess(tmp_path, 3)
    subset = [v for k, v in valid.items() if k.startswith("common.all.auto.")]
    assert len(subset) == 7 and all(subset)
