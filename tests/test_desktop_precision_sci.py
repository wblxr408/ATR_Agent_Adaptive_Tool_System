"""A blanket absolute tolerance cannot validate small, nonzero release effects."""

from __future__ import annotations

from pathlib import Path

from scripts.desktop_precision_sci import task

# Frozen through independent totals and a separate exact endpoint implementation.
BUDGET = """样本,策略,配组,任务,基准成功,候选成功,总量,非缓存,耗时
final,delayed,12,12,12,12,0.9786567523,0.9115598371,3.080872914e-17
all,instant,31,15,29,30,0.8378018340,0.6746379465,0.8014141142
final,instant,12,12,12,12,0.9786567523,0.9115598371,0.9676302953
all,delayed,31,15,29,30,0.8378018340,0.6746379465,0.01786726561
"""
DECISIONS = """场景,策略,非缓存,耗时,原始1,原始2,调整1,调整2,建议
final,delayed,0.9115598371,3.080872914e-17,0.000244140625,0.000244140625,0.0009765625,0.0009765625,1
all,instant,0.6746379465,0.8014141142,0.000396728515625,6.103515625e-05,0.001190185546875,0.000244140625,0
report,delayed,0.6217107996,-0.05481868170,0.00079345703125,0.93756103515625,0.00238037109375,0.93756103515625,0
conditional_dispatch,instant,0.7792346639,0.8558790632,6.103515625e-05,0.0001220703125,0.000244140625,0.000244140625,1
"""


def _start(root: Path) -> None:
    (root / "fleet.csv").write_bytes(task()["files"]["fleet.csv"])
    (root / "exposure.csv").write_text(BUDGET, encoding="utf-8-sig")


def test_zero_and_missing_success_are_rejected(tmp_path: Path) -> None:
    _start(tmp_path)
    grade = task()["verify"]
    assert all(grade(tmp_path, 1).values())
    for bad in ("0", "nan", "1e-17", "-3.080872914e-17"):
        (tmp_path / "exposure.csv").write_text(
            BUDGET.replace("3.080872914e-17", bad), encoding="utf-8"
        )
        score = grade(tmp_path, 1)
        assert not all(score.values()), "Precision loss is a material economic error"
        assert [k for k, v in score.items() if not v] == ["exposure.final.delayed.time"]
    (tmp_path / "exposure.csv").write_text(BUDGET.replace("29,30", "31,31"), encoding="utf-8")
    assert not grade(tmp_path, 1)["exposure.all.instant.candidate_ok"]


def test_inclusive_holm_boundary_and_complete_case_omissions(tmp_path: Path) -> None:
    _start(tmp_path)
    grade = task()["verify"]
    release = tmp_path / "release.csv"
    release.write_text(DECISIONS, encoding="utf-8")
    score = grade(tmp_path, 2)
    assert not all(score.values()), "All deletion scenarios are required"
    for key in ("final.delayed", "all.instant", "report.delayed", "conditional_dispatch.instant"):
        cells = [v for k, v in score.items() if k.startswith(f"release.{key}.")]
        assert len(cells) == 7 and all(cells)
    release.write_text(DECISIONS.replace("0.0009765625,1", "0.0009765625,0"), encoding="utf-8")
    assert not grade(tmp_path, 2)["release.final.delayed.recommend"]
